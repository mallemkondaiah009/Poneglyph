import asyncio
import csv
import hashlib
import io
import json
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional
import httpx
from bs4 import BeautifulSoup
from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter
from app.config import get_settings
from app.models.schemas import IngestEvent, IngestJobResponse
from app.services.vectorstore import get_vector_store
from app.services.vision import describe_image_with_groq, generate_ai_chunk_summary

logger = logging.getLogger(__name__)

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff"}
DOCLING_EXTENSIONS = {".pdf", ".docx", ".pptx", ".xlsx", ".html", ".htm", ".md", ".txt"}
SUPPORTED_EXTENSIONS = IMAGE_EXTENSIONS | DOCLING_EXTENSIONS | {".csv", ".json"}

# In-memory job tracker for FastAPI BackgroundTasks
INGEST_JOBS: dict[str, IngestJobResponse] = {}


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def create_job(source: str) -> IngestJobResponse:
    now = _now_iso()
    job = IngestJobResponse(
        job_id=uuid.uuid4().hex[:12],
        status="queued",
        stage="Queued for processing",
        source=source,
        created_at=now,
        updated_at=now,
    )
    INGEST_JOBS[job.job_id] = job
    return job


def _update_job(job_id: str, **kwargs) -> None:
    job = INGEST_JOBS.get(job_id)
    if not job:
        return
    for k, v in kwargs.items():
        setattr(job, k, v)
    job.updated_at = _now_iso()


def _push_event(job_id: str, label: str, detail: str = "", status: str = "running") -> None:
    job = INGEST_JOBS.get(job_id)
    if not job:
        return
    ts = datetime.now().strftime("%H:%M:%S")
    # Mark previous running events as done when advancing
    if status in ("running", "done"):
        for ev in job.events:
            if ev.status == "running":
                ev.status = "done"
    job.events.append(IngestEvent(time=ts, label=label, detail=detail, status=status))
    if len(job.events) > 40:
        job.events = job.events[-40:]
    job.updated_at = _now_iso()


def _push_preview(job_id: str, chunk_type: str, text: str, page: Optional[int] = None) -> None:
    job = INGEST_JOBS.get(job_id)
    if not job:
        return
    snippet = " ".join(text.strip().split())[:110]
    job.chunk_previews.append({"type": chunk_type, "page": page, "snippet": snippet})
    if len(job.chunk_previews) > 6:
        job.chunk_previews = job.chunk_previews[-6:]


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _unlock_pdf_if_needed(pdf_path: Path) -> Path:
    """Strip extraction-restriction flags from locked PDFs using pikepdf (from Multi_Model_RAG)."""
    try:
        import pikepdf

        unlocked_path = pdf_path.with_name(f"{pdf_path.stem}_unlocked.pdf")
        with pikepdf.open(pdf_path) as pdf:
            pdf.save(unlocked_path)
        return unlocked_path
    except Exception as exc:
        logger.warning("pikepdf unlock skipped for %s: %s", pdf_path.name, exc)
        return pdf_path


def _split_markdown_table(table_md: str, max_chars: int) -> list[str]:
    """Split a large Markdown table into row groups while preserving the header."""
    lines = [ln for ln in table_md.strip().splitlines() if ln.strip()]
    if len(table_md) <= max_chars or len(lines) <= 3:
        return [table_md.strip()] if table_md.strip() else []

    header = lines[:2]
    rows = lines[2:]
    chunks: list[str] = []
    current = list(header)
    current_len = sum(len(x) + 1 for x in current)

    for row in rows:
        if current_len + len(row) + 1 > max_chars and len(current) > 2:
            chunks.append("\n".join(current))
            current = list(header)
            current_len = sum(len(x) + 1 for x in current)
        current.append(row)
        current_len += len(row) + 1

    if len(current) > 2:
        chunks.append("\n".join(current))
    return chunks


def _build_text_splitter() -> RecursiveCharacterTextSplitter:
    settings = get_settings()
    return RecursiveCharacterTextSplitter(
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
        separators=["\n## ", "\n### ", "\n\n", "\n", ". ", " ", ""],
    )


def _save_parse_cache(file_hash: str, payload: dict[str, Any]) -> None:
    settings = get_settings()
    cache_file = settings.cache_dir / f"{file_hash}.json"
    try:
        cache_file.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError as exc:
        logger.warning("Failed to write parse cache %s: %s", cache_file, exc)


def _load_parse_cache(file_hash: str) -> Optional[dict[str, Any]]:
    settings = get_settings()
    cache_file = settings.cache_dir / f"{file_hash}.json"
    if not cache_file.exists():
        return None
    try:
        return json.loads(cache_file.read_text(encoding="utf-8"))
    except Exception as exc:
        logger.warning("Failed to read parse cache %s: %s", cache_file, exc)
        return None


def _extract_docling_items(file_path: Path, doc_id: str, source_name: str):
    """Run Docling conversion synchronously, extracting Markdown, tables (+ PNGs), and figures (+ PNGs)."""
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption
    from docling_core.types.doc import PictureItem, TableItem

    settings = get_settings()
    target_path = file_path
    unlocked_temp: Optional[Path] = None
    if file_path.suffix.lower() == ".pdf":
        unlocked = _unlock_pdf_if_needed(file_path)
        if unlocked != file_path:
            target_path = unlocked
            unlocked_temp = unlocked

    try:
        pdf_options = PdfPipelineOptions()
        pdf_options.generate_picture_images = True
        pdf_options.generate_table_images = True
        pdf_options.images_scale = 2.0

        converter = DocumentConverter(
            format_options={
                InputFormat.PDF: PdfFormatOption(pipeline_options=pdf_options),
            }
        )
        conv_res = converter.convert(target_path)
        doc = conv_res.document

        tables: list[dict[str, Any]] = []
        image_tasks: list[dict[str, Any]] = []

        table_counter = 0
        pic_counter = 0
        for element, _level in doc.iterate_items():
            page_no: Optional[int] = None
            if getattr(element, "prov", None):
                page_no = element.prov[0].page_no

            if isinstance(element, TableItem):
                try:
                    md_table = element.export_to_markdown(doc=doc)
                    if not md_table or not md_table.strip():
                        continue
                    table_counter += 1
                    table_img_url: Optional[str] = None
                    try:
                        tbl_img = element.get_image(doc)
                        if tbl_img is not None:
                            tbl_filename = f"{doc_id}_table_{table_counter}.png"
                            tbl_path = settings.images_dir / tbl_filename
                            tbl_img.save(tbl_path, "PNG")
                            table_img_url = f"/data/images/{tbl_filename}"
                    except Exception as img_exc:
                        logger.debug("Table snapshot skipped for %s: %s", source_name, img_exc)

                    tables.append(
                        {
                            "markdown": md_table.strip(),
                            "page": page_no,
                            "table_image_url": table_img_url,
                            "label": f"Table {table_counter}",
                        }
                    )
                except Exception as exc:
                    logger.warning("Failed to export TableItem from %s: %s", source_name, exc)

            elif isinstance(element, PictureItem):
                try:
                    pil_img = element.get_image(doc)
                    if pil_img is not None:
                        pic_counter += 1
                        img_filename = f"{doc_id}_fig_{pic_counter}.png"
                        img_path = settings.images_dir / img_filename
                        pil_img.save(img_path, "PNG")
                        image_tasks.append(
                            {
                                "path": str(img_path),
                                "image_url": f"/data/images/{img_filename}",
                                "page": page_no,
                                "label": f"Figure {pic_counter}",
                            }
                        )
                except Exception as exc:
                    logger.warning("Failed to extract PictureItem from %s: %s", source_name, exc)

        full_markdown = doc.export_to_markdown()
        return full_markdown, tables, image_tasks
    finally:
        if unlocked_temp is not None:
            try:
                unlocked_temp.unlink(missing_ok=True)
            except OSError:
                pass


async def process_file_job(
    job_id: str,
    file_path: Path,
    original_filename: str,
    replace_existing: bool = False,
) -> None:
    """Background task to parse, snapshot tables/images, caption, summarize, chunk, and index."""
    settings = get_settings()
    store = get_vector_store()
    ext = file_path.suffix.lower()

    try:
        file_bytes = file_path.read_bytes()
        file_hash = _sha256_bytes(file_bytes)
        existing_doc_id = store.find_doc_by_hash(file_hash)

        if existing_doc_id:
            if not replace_existing:
                _update_job(
                    job_id,
                    status="completed",
                    stage="Already indexed (skipped duplicate)",
                    doc_id=existing_doc_id,
                    duplicate=True,
                )
                return
            store.delete_document(existing_doc_id)

        doc_id = uuid.uuid4().hex[:12]
        created_at = _now_iso()
        # Persist original file so users can open the full PDF/document in-app
        safe_name = Path(original_filename).name
        saved_original = settings.files_dir / f"{doc_id}_{safe_name}"
        saved_original.write_bytes(file_bytes)

        chunks: list[Document] = []
        chunk_ids: list[str] = []
        text_count = 0
        table_count = 0
        image_count = 0

        def _append_chunk(
            content: str,
            chunk_type: str,
            page: Optional[int] = None,
            image_url: Optional[str] = None,
            table_image_url: Optional[str] = None,
            ai_summary: str = "",
        ) -> None:
            nonlocal text_count, table_count, image_count
            idx = len(chunks)
            cid = f"{doc_id}_{idx}"
            meta: dict[str, Any] = {
                "chunk_id": cid,
                "doc_id": doc_id,
                "source": original_filename,
                "source_type": "file",
                "file_ext": ext,
                "file_hash": file_hash,
                "chunk_type": chunk_type,
                "chunk_index": idx,
                "created_at": created_at,
            }
            if page is not None:
                meta["page"] = page
            if image_url:
                meta["image_url"] = image_url
            if table_image_url:
                meta["table_image_url"] = table_image_url
            if ai_summary:
                meta["ai_summary"] = ai_summary

            stored_text = f"{ai_summary}\n\n{content}" if ai_summary else content
            chunks.append(Document(page_content=stored_text, metadata=meta))
            chunk_ids.append(cid)
            if chunk_type == "table":
                table_count += 1
            elif chunk_type == "image":
                image_count += 1
            else:
                text_count += 1

        _update_job(job_id, status="parsing", progress=8, stage=f"Parsing {original_filename}...")
        _push_event(job_id, "Checking file hash & saving original", f"{len(file_bytes) // 1024} KB")

        if ext in IMAGE_EXTENSIONS:
            img_filename = f"{doc_id}_{Path(original_filename).name}"
            saved_img = settings.images_dir / img_filename
            saved_img.write_bytes(file_bytes)
            _update_job(job_id, status="captioning", progress=45, images_found=1, stage="Running Vision OCR...")
            _push_event(job_id, "Running OCR on image", original_filename)
            caption = await describe_image_with_groq(saved_img, context_hint=original_filename)
            _append_chunk(caption, chunk_type="image", image_url=f"/data/images/{img_filename}")
            _push_preview(job_id, "image", caption)

        elif ext == ".csv":
            decoded = file_bytes.decode("utf-8", errors="replace")
            rows = list(csv.reader(io.StringIO(decoded)))
            if rows:
                _push_event(job_id, "Converting CSV to Markdown table", f"{len(rows) - 1} rows")
                header = rows[0]
                md_lines = [
                    "| " + " | ".join(header) + " |",
                    "| " + " | ".join(["---"] * len(header)) + " |",
                ]
                for r in rows[1:]:
                    padded = (r + [""] * len(header))[: len(header)]
                    md_lines.append("| " + " | ".join(padded) + " |")
                split_tbls = _split_markdown_table("\n".join(md_lines), settings.chunk_size * 2)
                _update_job(job_id, status="captioning", progress=55, tables_found=1, stage=f"Chunking {len(split_tbls)} table block(s)...")
                summary = await generate_ai_chunk_summary(
                    "\n".join(md_lines), chunk_type="table", context_hint=original_filename
                )
                for tbl_chunk in split_tbls:
                    _append_chunk(tbl_chunk, chunk_type="table", ai_summary=summary)
                    _push_preview(job_id, "table", tbl_chunk)

        elif ext == ".json":
            decoded = file_bytes.decode("utf-8", errors="replace")
            try:
                parsed = json.loads(decoded)
                pretty = json.dumps(parsed, indent=2, ensure_ascii=False)
            except json.JSONDecodeError:
                pretty = decoded
            splitter = _build_text_splitter()
            parts = splitter.split_text(pretty)
            _push_event(job_id, "Splitting JSON into chunks", f"{len(parts)} chunks")
            _update_job(job_id, progress=65)
            for part in parts:
                _append_chunk(part, chunk_type="text")
                _push_preview(job_id, "text", part)

        elif ext in DOCLING_EXTENSIONS:
            cached = _load_parse_cache(file_hash)
            if cached and all(
                Path(t["path"]).exists() for t in cached.get("image_tasks", [])
            ) and all(
                (not t.get("table_image_url")) or (settings.images_dir / Path(t["table_image_url"]).name).exists()
                for t in cached.get("tables", [])
            ):
                _update_job(job_id, status="parsing", progress=40, stage="Loaded cached layout parse")
                _push_event(job_id, "Loaded parse from cache", original_filename, status="done")
                full_md = cached["full_md"]
                tables = cached["tables"]
                image_tasks = cached["image_tasks"]
            else:
                _update_job(job_id, status="parsing", progress=20, stage="Docling parsing layout, tables & figures...")
                _push_event(
                    job_id,
                    "Unlocking & parsing layout (Docling)",
                    "Extracting text, TableFormer tables & figures",
                )
                full_md, tables, image_tasks = await asyncio.to_thread(
                    _extract_docling_items, file_path, doc_id, original_filename
                )
                _save_parse_cache(
                    file_hash,
                    {
                        "source": original_filename,
                        "full_md": full_md,
                        "tables": tables,
                        "image_tasks": image_tasks,
                    },
                )

            _update_job(
                job_id,
                tables_found=len(tables),
                images_found=len(image_tasks),
                progress=45,
                stage=f"Found {len(tables)} table(s), {len(image_tasks)} figure(s)",
            )
            _push_event(
                job_id,
                "Layout extraction complete",
                f"{len(tables)} tables · {len(image_tasks)} figures",
                status="done",
            )

            # 1. Table chunks (+ pixel-perfect PNG snapshots + ONE AI summary per unique table)
            for idx_t, tbl in enumerate(tables, start=1):
                md_table = tbl["markdown"]
                page_no = tbl.get("page")
                tbl_img_url = tbl.get("table_image_url")
                tbl_label = tbl.get("label", f"Table {idx_t}")
                hint = (
                    f"{original_filename} ({tbl_label}, page {page_no})"
                    if page_no
                    else f"{original_filename} ({tbl_label})"
                )
                split_tables = _split_markdown_table(md_table, settings.chunk_size * 2)
                pct = 45 + int((idx_t / max(len(tables), 1)) * 18)
                _update_job(job_id, status="captioning", progress=pct, stage=f"Chunking {tbl_label} ({idx_t}/{len(tables)})...")
                _push_event(
                    job_id,
                    f"Processing {tbl_label}",
                    f"p.{page_no or '?'} · {len(split_tables)} chunk(s) + PNG snapshot",
                )
                table_summary = ""
                if split_tables:
                    table_summary = await generate_ai_chunk_summary(
                        md_table, chunk_type="table", context_hint=hint
                    )
                for tbl_chunk in split_tables:
                    _append_chunk(
                        tbl_chunk,
                        chunk_type="table",
                        page=page_no,
                        table_image_url=tbl_img_url,
                        ai_summary=table_summary,
                    )
                _push_preview(job_id, "table", md_table, page=page_no)

            # 2. Image / Figure chunks via Groq Vision (with RapidOCR fallback)
            if image_tasks:
                for idx_i, img_info in enumerate(image_tasks, start=1):
                    img_path = Path(img_info["path"])
                    img_url = img_info["image_url"]
                    page_no = img_info.get("page")
                    label = img_info.get("label", f"Figure {idx_i}")
                    hint = f"{original_filename} ({label}, page {page_no})" if page_no else f"{original_filename} ({label})"
                    pct = 63 + int((idx_i / max(len(image_tasks), 1)) * 17)
                    _update_job(
                        job_id,
                        status="captioning",
                        progress=pct,
                        stage=f"OCR {label} ({idx_i}/{len(image_tasks)})...",
                    )
                    _push_event(job_id, f"OCR & captioning {label}", f"p.{page_no or '?'}")
                    caption = await describe_image_with_groq(img_path, context_hint=hint)
                    summary = await generate_ai_chunk_summary(
                        caption, chunk_type="image", context_hint=hint
                    )
                    _append_chunk(
                        caption,
                        chunk_type="image",
                        page=page_no,
                        image_url=img_url,
                        ai_summary=summary,
                    )
                    _push_preview(job_id, "image", caption, page=page_no)

            # 3. Text chunks
            splitter = _build_text_splitter()
            text_parts = [p.strip() for p in splitter.split_text(full_md) if p.strip()]
            _push_event(job_id, "Splitting text sections", f"{len(text_parts)} chunks", status="done")
            for part in text_parts:
                _append_chunk(part, chunk_type="text")
            if text_parts:
                _push_preview(job_id, "text", text_parts[0])

        else:
            raise ValueError(f"Unsupported file extension: {ext}")

        if not chunks:
            raise ValueError(f"No extractable content found in {original_filename}.")

        _update_job(
            job_id,
            status="indexing",
            progress=88,
            stage=f"Embedding & indexing {len(chunks)} chunks...",
        )
        _push_event(
            job_id,
            "Embedding & indexing vectors",
            f"ChromaDB + bm25s ({len(chunks)} total chunks)",
        )
        store.add_documents(chunks, ids=chunk_ids)

        _push_event(
            job_id,
            "Ready to query",
            f"{len(tables) if ext in DOCLING_EXTENSIONS else table_count} tables · {image_count} images · {text_count} text",
            status="done",
        )
        _update_job(
            job_id,
            status="completed",
            progress=100,
            stage="Completed",
            doc_id=doc_id,
            chunks_added=len(chunks),
            text_chunks=text_count,
            table_chunks=table_count,
            image_chunks=image_count,
        )
    except Exception as exc:
        logger.exception("Ingestion failed for %s", original_filename)
        _update_job(job_id, status="failed", stage="Failed", error=str(exc))
    finally:
        try:
            file_path.unlink(missing_ok=True)
        except OSError:
            pass


async def process_url_job(job_id: str, url: str, replace_existing: bool = False) -> None:
    """Background task to fetch, parse, chunk, and index a web URL."""
    store = get_vector_store()
    try:
        url_hash = _sha256_bytes(url.encode("utf-8"))
        existing_doc_id = store.find_doc_by_hash(url_hash)
        if existing_doc_id:
            if not replace_existing:
                _update_job(
                    job_id,
                    status="completed",
                    stage="URL already indexed (skipped duplicate)",
                    doc_id=existing_doc_id,
                    duplicate=True,
                )
                return
            store.delete_document(existing_doc_id)

        _update_job(job_id, status="parsing", stage=f"Fetching {url}...")
        async with httpx.AsyncClient(follow_redirects=True, timeout=20.0) as client:
            resp = await client.get(url, headers={"User-Agent": "Poneglyph-RAG/1.0"})
            resp.raise_for_status()

        soup = BeautifulSoup(resp.text, "lxml")
        for tag in soup(["script", "style", "noscript", "nav", "footer", "header"]):
            tag.decompose()
        title = soup.title.string.strip() if soup.title and soup.title.string else url
        text = "\n".join(line.strip() for line in soup.get_text("\n").splitlines() if line.strip())

        if not text:
            raise ValueError(f"No readable text found at {url}")

        doc_id = uuid.uuid4().hex[:12]
        created_at = _now_iso()
        splitter = _build_text_splitter()
        parts = splitter.split_text(text)

        chunks: list[Document] = []
        chunk_ids: list[str] = []
        for idx, part in enumerate(parts):
            cid = f"{doc_id}_{idx}"
            chunks.append(
                Document(
                    page_content=part,
                    metadata={
                        "doc_id": doc_id,
                        "source": title,
                        "url": url,
                        "source_type": "web",
                        "file_hash": url_hash,
                        "chunk_type": "text",
                        "chunk_index": idx,
                        "created_at": created_at,
                    },
                )
            )
            chunk_ids.append(cid)

        _update_job(job_id, status="indexing", stage=f"Indexing {len(chunks)} web chunks...")
        store.add_documents(chunks, ids=chunk_ids)

        _update_job(
            job_id,
            status="completed",
            stage="Completed",
            doc_id=doc_id,
            chunks_added=len(chunks),
            text_chunks=len(chunks),
        )
    except Exception as exc:
        logger.exception("URL ingestion failed for %s", url)
        _update_job(job_id, status="failed", stage="Failed", error=str(exc))
