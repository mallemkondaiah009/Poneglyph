import asyncio
import csv
import hashlib
import io
import json
import logging
import uuid
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional
import httpx
from bs4 import BeautifulSoup
from langchain_core.documents import Document
from langchain_text_splitters import RecursiveCharacterTextSplitter
from app.config import get_settings
from app.models.schemas import IngestEvent, IngestJobResponse
from app.services.chunking import _build_token_splitter, split_markdown_parent_child, split_markdown_with_headings
from app.services.job_store import get_job_store
from app.services.tabular import get_tabular_store
from app.services.vectorstore import get_vector_store
from app.services.vision import describe_image_with_groq, generate_ai_chunk_summary

logger = logging.getLogger(__name__)

IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff"}
HTML_EXTENSIONS = {".html", ".htm"}
DOCLING_EXTENSIONS = {".pdf", ".docx", ".pptx", ".xlsx", ".md", ".txt"}
SUPPORTED_EXTENSIONS = IMAGE_EXTENSIONS | HTML_EXTENSIONS | DOCLING_EXTENSIONS | {".csv", ".json"}

# Ephemeral cache of active jobs + in-process SSE subscribers (SQLite is the source of truth)
INGEST_JOBS: dict[str, IngestJobResponse] = {}
_JOB_SUBSCRIBERS: dict[str, set[tuple[asyncio.AbstractEventLoop, asyncio.Queue]]] = {}
_JOB_LAST_WRITE: dict[str, tuple[str, float]] = {}  # job_id -> (status, monotonic_ts)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _notify_subscribers(job: IngestJobResponse) -> None:
    subs = _JOB_SUBSCRIBERS.get(job.job_id)
    if not subs:
        return
    payload = job.model_dump_json()
    dead: list[tuple[asyncio.AbstractEventLoop, asyncio.Queue]] = []
    for loop, q in list(subs):
        try:
            loop.call_soon_threadsafe(q.put_nowait, payload)
        except Exception:
            dead.append((loop, q))
    for item in dead:
        subs.discard(item)


def _persist_and_notify(job: IngestJobResponse) -> None:
    import time as _time

    _notify_subscribers(job)
    # Always persist status transitions & terminal states; throttle rapid mid-stage ticks (>=250ms)
    now_m = _time.monotonic()
    last_status, last_ts = _JOB_LAST_WRITE.get(job.job_id, ("", 0.0))
    is_terminal = job.status in ("completed", "failed")
    if is_terminal or job.status != last_status or (now_m - last_ts) >= 0.25:
        try:
            get_job_store().save_job(job)
            _JOB_LAST_WRITE[job.job_id] = (job.status, now_m)
            if is_terminal:
                _JOB_LAST_WRITE.pop(job.job_id, None)
        except Exception as exc:
            logger.warning("Failed to persist job %s to SQLite: %s", job.job_id, exc)


def get_job(job_id: str) -> Optional[IngestJobResponse]:
    """Return job from memory cache or SQLite store (survives server restarts)."""
    job = INGEST_JOBS.get(job_id)
    if job is not None:
        return job
    persisted = get_job_store().get_job(job_id)
    if persisted is not None:
        INGEST_JOBS[job_id] = persisted
    return persisted


def subscribe_job(job_id: str, loop: asyncio.AbstractEventLoop) -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue()
    _JOB_SUBSCRIBERS.setdefault(job_id, set()).add((loop, q))
    return q


def unsubscribe_job(job_id: str, loop: asyncio.AbstractEventLoop, q: asyncio.Queue) -> None:
    subs = _JOB_SUBSCRIBERS.get(job_id)
    if not subs:
        return
    subs.discard((loop, q))
    if not subs:
        _JOB_SUBSCRIBERS.pop(job_id, None)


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
    _persist_and_notify(job)
    try:
        get_job_store().prune_old_jobs(keep=100)
    except Exception:
        pass
    return job


def _update_job(job_id: str, **kwargs) -> None:
    job = get_job(job_id)
    if not job:
        return
    for k, v in kwargs.items():
        setattr(job, k, v)
    job.updated_at = _now_iso()
    _persist_and_notify(job)


def _push_event(job_id: str, label: str, detail: str = "", status: str = "running") -> None:
    job = get_job(job_id)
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
    _persist_and_notify(job)


def _push_preview(
    job_id: str,
    chunk_type: str,
    text: str,
    page: Optional[int] = None,
    image_url: Optional[str] = None,
    table_image_url: Optional[str] = None,
) -> None:
    job = get_job(job_id)
    if not job:
        return
    limit = 600 if chunk_type == "table" else 260
    snippet = text.strip()[:limit]
    item = {"type": chunk_type, "page": page, "snippet": snippet}
    if image_url:
        item["image_url"] = image_url
    if table_image_url:
        item["table_image_url"] = table_image_url
    job.chunk_previews.append(item)
    if len(job.chunk_previews) > 40:
        job.chunk_previews = job.chunk_previews[-40:]
    job.updated_at = _now_iso()
    _persist_and_notify(job)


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
    return _build_token_splitter(max_tokens=320, overlap_tokens=50)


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


@lru_cache
def _get_docling_converter():
    """Singleton DocumentConverter so Heron layout + TableFormer models stay warm in RAM across uploads."""
    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    pdf_options = PdfPipelineOptions()
    pdf_options.generate_picture_images = True
    pdf_options.generate_table_images = True
    pdf_options.images_scale = 2.0

    return DocumentConverter(
        format_options={
            InputFormat.PDF: PdfFormatOption(pipeline_options=pdf_options),
        }
    )


def _extract_docling_items(file_path: Path, doc_id: str, source_name: str):
    """Run Docling conversion synchronously using the cached converter, extracting Markdown, tables (+ PNGs), and figures (+ PNGs)."""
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
        converter = _get_docling_converter()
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
            parent_content: str = "",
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
            if parent_content:
                meta["parent_content"] = parent_content[:3600]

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

        if ext in (".csv", ".xlsx"):
            registered = await asyncio.to_thread(
                get_tabular_store().register_file_tables,
                doc_id,
                saved_original,
                original_filename,
            )
            if registered:
                _push_event(
                    job_id,
                    "Registered SQL tables (DuckDB)",
                    f"{len(registered)} sheet(s) ready for exact SQL analytics",
                    status="done",
                )

        if ext in IMAGE_EXTENSIONS:
            img_filename = f"{doc_id}_{Path(original_filename).name}"
            saved_img = settings.images_dir / img_filename
            saved_img.write_bytes(file_bytes)
            _update_job(job_id, status="captioning", progress=45, images_found=1, stage="Running Vision OCR...")
            _push_event(job_id, "Running OCR on image", original_filename)
            caption = await describe_image_with_groq(saved_img, context_hint=original_filename)
            _append_chunk(caption, chunk_type="image", image_url=f"/data/images/{img_filename}")
            _push_preview(job_id, "image", caption, image_url=f"/data/images/{img_filename}")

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

        elif ext in HTML_EXTENSIONS:
            from app.services.web_crawler import (
                SyncBrowserRenderer,
                extract_page_content,
                looks_like_js_shell,
            )

            raw_html = file_path.read_text(encoding="utf-8", errors="replace")
            file_url = saved_original.resolve().as_uri()
            _update_job(job_id, status="parsing", progress=20, stage="Parsing HTML document...")
            _push_event(job_id, "Parsing HTML file", original_filename, status="running")

            views: list[tuple[str, dict]] = []
            parsed_static = extract_page_content(raw_html, file_url, "")
            needs_js = looks_like_js_shell(raw_html, parsed_static["text"]) or (
                len(raw_html) > 6000 and len(parsed_static["text"]) < max(500, int(len(raw_html) * 0.08))
            )

            if needs_js:
                _push_event(job_id, "Detected interactive JS HTML", "Rendering with Playwright Chromium", status="running")
                renderer = SyncBrowserRenderer()
                try:
                    rendered_html = await asyncio.to_thread(renderer.render, file_url, 18000)
                    if rendered_html:
                        base_parsed = extract_page_content(rendered_html, file_url, "")
                        if len(base_parsed["text"]) > len(parsed_static["text"]):
                            views.append((base_parsed["title"] or original_filename, base_parsed))
                        else:
                            views.append((parsed_static["title"] or original_filename, parsed_static))

                        # Capture all unique hash-routed / select-switched views inside the HTML app
                        from bs4 import BeautifulSoup as _BS

                        _soup = _BS(rendered_html, "lxml")
                        hash_targets: list[tuple[str, str]] = []
                        seen_h: set[str] = set()
                        for opt in _soup.select("select option[value]"):
                            val = str(opt.get("value") or "").strip()
                            lbl = opt.get_text(" ", strip=True) or val
                            if val and val not in seen_h:
                                seen_h.add(val)
                                hash_targets.append((f"#lesson/{val}", lbl))
                        for a in _soup.select("a[href^='#']"):
                            href = str(a.get("href") or "").strip()
                            lbl = a.get_text(" ", strip=True) or href
                            if href and href != "#" and href not in seen_h:
                                seen_h.add(href)
                                hash_targets.append((href, lbl))

                        # Deduplicate & cap views
                        seen_sigs: set[str] = {views[0][1]["text"][:200]} if views else set()
                        for h_url, h_lbl in hash_targets[:30]:
                            target_url = f"{file_url}{h_url}"
                            v_html = await asyncio.to_thread(renderer.render, target_url, 12000)
                            if not v_html:
                                continue
                            v_parsed = extract_page_content(v_html, target_url, "")
                            sig = v_parsed["text"][:200]
                            if v_parsed["text"] and sig not in seen_sigs:
                                seen_sigs.add(sig)
                                views.append((h_lbl, v_parsed))
                        _push_event(job_id, "JS rendering complete", f"{len(views)} view(s) extracted", status="done")
                finally:
                    await asyncio.to_thread(renderer.close)

            if not views:
                views.append((parsed_static["title"] or original_filename, parsed_static))

            # Build chunks (parent-child text + deduplicated tables)
            seen_tbl_hashes: set[str] = set()
            table_idx = 0
            for v_idx, (v_title, v_data) in enumerate(views, start=1):
                for tbl in v_data["tables"]:
                    th = _sha256_bytes(tbl["markdown"].encode("utf-8"))
                    if th in seen_tbl_hashes:
                        continue
                    seen_tbl_hashes.add(th)
                    table_idx += 1
                    label = tbl["caption"] or f"Table {table_idx} ({v_title})"
                    for sub in _split_markdown_table(tbl["markdown"], max_chars=1600):
                        _append_chunk(f"[{label}]\n\n{sub}", chunk_type="table", page=v_idx)
                    _push_preview(job_id, "table", f"{label}: {tbl['markdown'][:500]}", page=v_idx)

                if v_data["text"]:
                    pc_items = split_markdown_parent_child(
                        v_data["text"],
                        child_tokens=180,
                        overlap_tokens=30,
                        parent_tokens=680,
                        doc_title=v_title,
                    )
                    for item in pc_items:
                        _append_chunk(item["content"], chunk_type="text", page=v_idx, parent_content=item["parent_content"])
                    if pc_items and v_idx <= 4:
                        _push_preview(job_id, "text", pc_items[0]["content"], page=v_idx)

            _update_job(job_id, tables_found=table_idx, progress=75)
            _push_event(
                job_id,
                "Extracted HTML content",
                f"{len(views)} view(s) · {table_idx} table(s) · {text_count} text chunks",
                status="done",
            )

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

            # 1. Table chunks (+ pixel-perfect PNG snapshots + bounded concurrent AI summaries)
            if tables:
                tbl_sem = asyncio.Semaphore(4)
                tbl_done = 0

                async def _summarize_table(idx_t: int, tbl: dict[str, Any]) -> str:
                    nonlocal tbl_done
                    page_no = tbl.get("page")
                    tbl_label = tbl.get("label", f"Table {idx_t}")
                    hint = (
                        f"{original_filename} ({tbl_label}, page {page_no})"
                        if page_no
                        else f"{original_filename} ({tbl_label})"
                    )
                    async with tbl_sem:
                        summary = await generate_ai_chunk_summary(
                            tbl["markdown"], chunk_type="table", context_hint=hint
                        )
                    tbl_done += 1
                    pct = 45 + int((tbl_done / max(len(tables), 1)) * 18)
                    _update_job(job_id, status="captioning", progress=pct, stage=f"Summarizing tables ({tbl_done}/{len(tables)})...")
                    return summary

                _update_job(job_id, status="captioning", progress=45, stage=f"Processing {len(tables)} table(s)...")
                table_summaries = await asyncio.gather(
                    *[_summarize_table(i, t) for i, t in enumerate(tables, start=1)]
                )
                for idx_t, (tbl, table_summary) in enumerate(zip(tables, table_summaries), start=1):
                    md_table = tbl["markdown"]
                    page_no = tbl.get("page")
                    tbl_img_url = tbl.get("table_image_url")
                    tbl_label = tbl.get("label", f"Table {idx_t}")
                    split_tables = _split_markdown_table(md_table, settings.chunk_size * 2)
                    _push_event(
                        job_id,
                        f"Processing {tbl_label}",
                        f"p.{page_no or '?'} · {len(split_tables)} chunk(s) + PNG snapshot",
                        status="done",
                    )
                    for tbl_chunk in split_tables:
                        _append_chunk(
                            tbl_chunk,
                            chunk_type="table",
                            page=page_no,
                            table_image_url=tbl_img_url,
                            ai_summary=table_summary,
                        )
                    _push_preview(job_id, "table", md_table, page=page_no, table_image_url=tbl_img_url)

            # 2. Image / Figure chunks via bounded concurrent Vision OCR (Gemini -> Groq -> RapidOCR)
            if image_tasks:
                img_sem = asyncio.Semaphore(4)
                img_done = 0

                async def _ocr_image(idx_i: int, img_info: dict[str, Any]) -> tuple[dict[str, Any], str, str]:
                    nonlocal img_done
                    img_path = Path(img_info["path"])
                    page_no = img_info.get("page")
                    label = img_info.get("label", f"Figure {idx_i}")
                    hint = f"{original_filename} ({label}, page {page_no})" if page_no else f"{original_filename} ({label})"
                    async with img_sem:
                        caption = await describe_image_with_groq(img_path, context_hint=hint)
                        summary = await generate_ai_chunk_summary(
                            caption, chunk_type="image", context_hint=hint
                        )
                    img_done += 1
                    pct = 63 + int((img_done / max(len(image_tasks), 1)) * 17)
                    _update_job(
                        job_id,
                        status="captioning",
                        progress=pct,
                        stage=f"OCR figures ({img_done}/{len(image_tasks)})...",
                    )
                    _push_event(job_id, f"OCR & captioning {label}", f"p.{page_no or '?'}", status="done")
                    return img_info, caption, summary

                _update_job(
                    job_id,
                    status="captioning",
                    progress=63,
                    stage=f"OCR {len(image_tasks)} figure(s) in parallel...",
                )
                ocr_results = await asyncio.gather(
                    *[_ocr_image(i, info) for i, info in enumerate(image_tasks, start=1)]
                )
                for img_info, caption, summary in ocr_results:
                    img_url = img_info["image_url"]
                    page_no = img_info.get("page")
                    _append_chunk(
                        caption,
                        chunk_type="image",
                        page=page_no,
                        image_url=img_url,
                        ai_summary=summary,
                    )
                    _push_preview(job_id, "image", caption, page=page_no, image_url=img_url)

            # 3. Parent-Child (Small-to-Big) heading-aware, token-sized text chunks
            pc_items = split_markdown_parent_child(
                full_md,
                child_tokens=180,
                overlap_tokens=30,
                parent_tokens=680,
                doc_title=Path(original_filename).stem,
            )
            _push_event(job_id, "Splitting text sections", f"{len(pc_items)} child chunks (parent-child)", status="done")
            for item in pc_items:
                _append_chunk(item["content"], chunk_type="text", parent_content=item["parent_content"])
            for item in pc_items[:6]:
                _push_preview(job_id, "text", item["content"])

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


async def process_url_job(
    job_id: str,
    url: str,
    replace_existing: bool = False,
    max_pages: int = 0,
    max_depth: int = 0,
    max_images: int = 0,
) -> None:
    """Dynamic full-site BFS crawler: all discovered pages, HTML tables, all unique images + OCR, live SSE."""
    from collections import deque
    from urllib.parse import urlparse
    from app.services.web_crawler import (
        SyncBrowserRenderer,
        USER_AGENT,
        discover_sitemap_urls,
        download_web_image,
        extract_page_content,
        looks_like_js_shell,
        normalize_url,
    )

    # 0 = dynamic (crawl everything discovered up to generous safety ceilings)
    effective_max_pages = max_pages if max_pages > 0 else 200
    effective_max_depth = max_depth if max_depth > 0 else 6
    effective_max_images = max_images if max_images > 0 else 300

    store = get_vector_store()
    settings = get_settings()
    try:
        root_url = normalize_url(url) or url.strip()
        root_host = urlparse(root_url).netloc
        url_hash = _sha256_bytes(root_url.encode("utf-8"))

        _update_job(job_id, status="parsing", progress=5, stage="Checking website...")
        _push_event(job_id, "Checking URL hash", root_url, status="running")

        existing_doc_id = store.find_doc_by_hash(url_hash)
        if existing_doc_id:
            if not replace_existing:
                _push_event(job_id, "Already indexed", "Skipped duplicate site", status="done")
                _update_job(
                    job_id,
                    status="completed",
                    progress=100,
                    stage="URL already indexed (skipped duplicate)",
                    doc_id=existing_doc_id,
                    duplicate=True,
                )
                return
            store.delete_document(existing_doc_id)
            _push_event(job_id, "Removed previous snapshot", existing_doc_id, status="done")

        doc_id = uuid.uuid4().hex[:12]
        created_at = _now_iso()
        splitter = _build_text_splitter()

        pages: list[dict] = []
        visited: set[str] = set()
        queue: deque[tuple[str, int]] = deque([(root_url, 0)])
        seen_table_hashes: set[str] = set()
        candidate_images: list[dict] = []
        seen_image_urls: set[str] = set()

        async with httpx.AsyncClient(
            follow_redirects=True,
            timeout=12.0,
            headers={"User-Agent": USER_AGENT},
        ) as client:
            # Sitemap discovery boost
            _push_event(job_id, "Checking sitemap.xml", root_host, status="running")
            sitemap_urls = await discover_sitemap_urls(client, root_url, root_host, limit=effective_max_pages)
            if sitemap_urls:
                for su in sitemap_urls:
                    if su != root_url and su not in {u for u, _ in queue}:
                        queue.append((su, 1))
                _push_event(job_id, "Sitemap discovered", f"{len(sitemap_urls)} URL(s)", status="done")
            else:
                _push_event(job_id, "Crawling internal links", "dynamic full-site discovery", status="done")

            browser_renderer: Optional[SyncBrowserRenderer] = None
            use_browser = False
            try:
                # Dynamic BFS same-site crawl across ALL discovered pages
                while queue and len(pages) < effective_max_pages:
                    cur_url, depth = queue.popleft()
                    if cur_url in visited:
                        continue
                    visited.add(cur_url)

                    total_est = max(len(pages) + 1, min(effective_max_pages, len(visited) + len(queue)))
                    pct = 10 + int((len(pages) / max(1, total_est)) * 38)
                    _update_job(job_id, status="parsing", progress=min(48, pct), stage=f"Crawling page {len(pages) + 1} of ~{total_est}...")
                    _push_event(job_id, f"Fetching page {len(pages) + 1}", cur_url, status="running")

                    parsed = None
                    final_page_url = cur_url
                    if use_browser:
                        # Sticky browser mode: reuse single Chromium session for all remaining pages
                        if browser_renderer is None:
                            browser_renderer = SyncBrowserRenderer()
                        rendered_html = await asyncio.to_thread(browser_renderer.render, cur_url)
                        if rendered_html:
                            parsed = extract_page_content(rendered_html, cur_url, root_host)
                    else:
                        try:
                            resp = await client.get(cur_url)
                            if resp.status_code != 200:
                                continue
                            ctype = resp.headers.get("content-type", "").lower()
                            if "text/html" not in ctype and "application/xhtml" not in ctype:
                                continue
                            final_page_url = str(resp.url)
                            parsed = extract_page_content(resp.text, final_page_url, root_host)
                            # Hybrid fallback: switch to reusable Playwright Chromium on JS/SPA sites
                            if looks_like_js_shell(resp.text, parsed["text"]):
                                _push_event(job_id, "Detected dynamic JS site", "Enabling Playwright Chromium", status="running")
                                browser_renderer = SyncBrowserRenderer()
                                rendered_html = await asyncio.to_thread(browser_renderer.render, final_page_url)
                                if rendered_html:
                                    rendered_parsed = extract_page_content(rendered_html, final_page_url, root_host)
                                    if (
                                        len(rendered_parsed["text"]) > len(parsed["text"])
                                        or len(rendered_parsed["tables"]) > len(parsed["tables"])
                                        or len(rendered_parsed["images"]) > len(parsed["images"])
                                    ):
                                        parsed = rendered_parsed
                                        use_browser = True
                                        _push_event(job_id, "JS rendering complete", f"{len(parsed['text'])} chars · {len(parsed['images'])} img", status="done")
                        except Exception as exc:
                            logger.warning("Skipping %s: %s", cur_url, exc)
                            continue

                    if parsed is None:
                        continue

                    pages.append(parsed)
                    _push_event(
                        job_id,
                        f"Parsed: {parsed['title'][:42]}",
                        f"{len(parsed['tables'])} tbl · {len(parsed['images'])} img",
                        status="done",
                    )

                    # Collect ALL unique images across ALL crawled pages
                    for img in parsed["images"]:
                        if img["url"] not in seen_image_urls and len(candidate_images) < effective_max_images:
                            seen_image_urls.add(img["url"])
                            candidate_images.append({**img, "page_url": parsed["url"], "page_title": parsed["title"]})

                    # Enqueue discovered internal links dynamically
                    if depth < effective_max_depth:
                        for link in parsed["links"]:
                            if link not in visited and len(visited) + len(queue) < effective_max_pages * 3:
                                queue.append((link, depth + 1))

                    await asyncio.sleep(0.08)

                # If this is a button-navigated SPA with zero discovered <a href> links (e.g. React dashboard),
                # safely click through visible nav/sidebar/tab buttons to capture every view!
                if use_browser and browser_renderer is not None and len(pages) == 1 and not sitemap_urls:
                    _push_event(job_id, "Exploring SPA tabs/views", root_url, status="running")
                    spa_views = await asyncio.to_thread(browser_renderer.render_spa_views, root_url, 18000, 15)
                    for v_label, v_html in spa_views:
                        v_parsed = extract_page_content(v_html, f"{root_url}#{v_label.lower().replace(' ', '-')}", root_host)
                        v_parsed["title"] = f"{pages[0]['title']} — {v_label}"
                        pages.append(v_parsed)
                        _push_event(
                            job_id,
                            f"View: {v_label}",
                            f"{len(v_parsed['tables'])} tbl · {len(v_parsed['images'])} img",
                            status="done",
                        )
                        for img in v_parsed["images"]:
                            if img["url"] not in seen_image_urls and len(candidate_images) < effective_max_images:
                                seen_image_urls.add(img["url"])
                                candidate_images.append({**img, "page_url": v_parsed["url"], "page_title": v_parsed["title"]})
            finally:
                if browser_renderer is not None:
                    await asyncio.to_thread(browser_renderer.close)

            if not pages:
                raise ValueError(f"No readable HTML pages found at {root_url}")

            site_title = pages[0]["title"] or root_host
            chunks: list[Document] = []
            chunk_ids: list[str] = []
            text_count = 0
            table_count = 0
            image_count = 0
            global_table_idx = 0

            # 1) Chunk page text + HTML tables
            _update_job(job_id, status="parsing", progress=48, stage=f"Extracting text & tables from {len(pages)} page(s)...")
            for p_idx, page in enumerate(pages, start=1):
                page_url = page["url"]
                page_title = page["title"]

                # Tables first (dedup repeated layout/footer tables across pages)
                for tbl in page["tables"]:
                    thash = _sha256_bytes(tbl["markdown"].encode("utf-8"))
                    if thash in seen_table_hashes:
                        continue
                    seen_table_hashes.add(thash)
                    global_table_idx += 1

                    _update_job(job_id, tables_found=global_table_idx)
                    label = tbl["caption"] or f"Table {global_table_idx}"
                    sub_tables = _split_markdown_table(tbl["markdown"], max_chars=1600)
                    _push_event(
                        job_id,
                        f"Processing {label}",
                        f"page {p_idx} · {len(sub_tables)} chunk(s)",
                        status="done",
                    )

                    summary = ""
                    if settings.ai_chunk_summaries:
                        try:
                            summary = await generate_ai_chunk_summary(tbl["markdown"][:2000], chunk_type="table")
                        except Exception:
                            summary = ""

                    for part in sub_tables:
                        cid = f"{doc_id}_{len(chunks)}"
                        header_prefix = f"[{label} from {page_title} ({page_url})]"
                        if summary:
                            content = f"{header_prefix}\nSummary: {summary}\n\n{part}"
                        else:
                            content = f"{header_prefix}\n\n{part}"
                        chunks.append(
                            Document(
                                page_content=content,
                                metadata={
                                    "doc_id": doc_id,
                                    "source": site_title,
                                    "url": page_url,
                                    "root_url": root_url,
                                    "source_type": "web",
                                    "file_hash": url_hash,
                                    "chunk_type": "table",
                                    "chunk_id": cid,
                                    "chunk_index": len(chunks),
                                    "page": p_idx,
                                    "created_at": created_at,
                                },
                            )
                        )
                        chunk_ids.append(cid)
                        table_count += 1
                    _push_preview(job_id, "table", f"{label}: {tbl['markdown'][:500]}", page=p_idx)

                # Main text (parent-child, heading-aware, token-sized)
                if page["text"]:
                    pc_items = split_markdown_parent_child(
                        page["text"],
                        child_tokens=180,
                        overlap_tokens=30,
                        parent_tokens=680,
                        doc_title=page_title,
                    )
                    for item in pc_items:
                        cid = f"{doc_id}_{len(chunks)}"
                        content = f"[Page: {page_title} ({page_url})]\n{item['content']}"
                        parent_content = f"[Page: {page_title} ({page_url})]\n{item['parent_content']}"
                        chunks.append(
                            Document(
                                page_content=content,
                                metadata={
                                    "doc_id": doc_id,
                                    "source": site_title,
                                    "url": page_url,
                                    "root_url": root_url,
                                    "source_type": "web",
                                    "file_hash": url_hash,
                                    "chunk_type": "text",
                                    "chunk_id": cid,
                                    "chunk_index": len(chunks),
                                    "page": p_idx,
                                    "parent_content": parent_content[:3600],
                                    "created_at": created_at,
                                },
                            )
                        )
                        chunk_ids.append(cid)
                        text_count += 1
                    if pc_items:
                        _push_preview(job_id, "text", pc_items[0]["content"], page=p_idx)

            # 2) Download & OCR/caption ALL unique web images concurrently (bounded Semaphore(4))
            if candidate_images:
                seen_img_hashes: set[str] = set()
                total_candidates = len(candidate_images)
                web_sem = asyncio.Semaphore(4)
                done_count = 0
                accepted_paths: list[tuple[int, dict[str, Any], str, Path]] = []

                _update_job(
                    job_id,
                    status="captioning",
                    progress=58,
                    stage=f"Downloading & analyzing {total_candidates} unique image(s)...",
                )

                # Fast parallel download + SHA-256 byte dedup first
                async def _dl_one(c_idx: int, img_meta: dict[str, Any]):
                    temp_name = f"{doc_id}_web_{c_idx}.png"
                    dest = settings.images_dir / temp_name
                    async with web_sem:
                        saved = await download_web_image(client, img_meta["url"], dest)
                    if saved is None:
                        return None
                    try:
                        img_hash = _sha256_bytes(saved.read_bytes())
                    except OSError:
                        return None
                    return c_idx, img_meta, temp_name, saved, img_hash

                dl_results = await asyncio.gather(
                    *[_dl_one(i, m) for i, m in enumerate(candidate_images, start=1)]
                )
                for res in dl_results:
                    if res is None:
                        continue
                    c_idx, img_meta, temp_name, saved, img_hash = res
                    if img_hash in seen_img_hashes or len(accepted_paths) >= effective_max_images:
                        saved.unlink(missing_ok=True)
                        continue
                    seen_img_hashes.add(img_hash)
                    accepted_paths.append((len(accepted_paths) + 1, img_meta, temp_name, saved))

                # Parallel Vision OCR across unique images
                async def _ocr_web_one(img_idx: int, img_meta: dict[str, Any], img_filename: str, saved: Path):
                    nonlocal done_count
                    async with web_sem:
                        try:
                            ocr_text = await describe_image_with_groq(saved)
                        except Exception as exc:
                            logger.warning("Image OCR skipped for %s: %s", img_meta["url"], exc)
                            ocr_text = img_meta["alt"] or img_meta["caption"] or ""
                    done_count += 1
                    pct = 62 + int((done_count / max(1, len(accepted_paths))) * 24)
                    _update_job(
                        job_id,
                        images_found=done_count,
                        progress=min(86, pct),
                        stage=f"OCR images ({done_count}/{len(accepted_paths)})...",
                    )
                    _push_event(
                        job_id,
                        f"OCR & captioning Image {img_idx}",
                        img_meta["alt"][:40] or img_meta["page_title"][:40],
                        status="done",
                    )
                    return img_idx, img_meta, img_filename, saved, ocr_text

                ocr_web_results = await asyncio.gather(
                    *[_ocr_web_one(idx, meta, fname, path) for idx, meta, fname, path in accepted_paths]
                )
                for img_idx, img_meta, img_filename, saved, ocr_text in ocr_web_results:
                    if not ocr_text.strip() and not img_meta["alt"] and not img_meta["caption"]:
                        saved.unlink(missing_ok=True)
                        continue
                    image_url_rel = f"/data/images/{img_filename}"
                    cid = f"{doc_id}_{len(chunks)}"
                    label_parts = [f"[Image {img_idx} from {img_meta['page_title']} ({img_meta['page_url']})]"]
                    if img_meta["alt"]:
                        label_parts.append(f"Alt: {img_meta['alt']}")
                    if img_meta["caption"]:
                        label_parts.append(f"Caption: {img_meta['caption']}")
                    if ocr_text.strip():
                        label_parts.append(f"\n{ocr_text.strip()}")
                    content = "\n".join(label_parts)
                    chunks.append(
                        Document(
                            page_content=content,
                            metadata={
                                "doc_id": doc_id,
                                "source": site_title,
                                "url": img_meta["page_url"],
                                "root_url": root_url,
                                "image_url": image_url_rel,
                                "source_type": "web",
                                "file_hash": url_hash,
                                "chunk_type": "image",
                                "chunk_id": cid,
                                "chunk_index": len(chunks),
                                "created_at": created_at,
                            },
                        )
                    )
                    chunk_ids.append(cid)
                    image_count += 1
                    _push_preview(job_id, "image", content, image_url=image_url_rel)

        if not chunks:
            raise ValueError(f"No indexable content extracted from {root_url}")

        # 3) Embed & index into ChromaDB + bm25s
        _update_job(
            job_id,
            status="indexing",
            progress=88,
            stage=f"Embedding & indexing {len(chunks)} chunks...",
        )
        _push_event(
            job_id,
            "Embedding & indexing vectors",
            f"ChromaDB + bm25s ({len(chunks)} chunks from {len(pages)} page(s))",
            status="running",
        )
        store.add_documents(chunks, ids=chunk_ids)

        _push_event(
            job_id,
            "Ready to query",
            f"{len(pages)} page(s) · {global_table_idx} tables · {image_count} images · {text_count} text",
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
            tables_found=global_table_idx,
            images_found=image_count,
        )
    except Exception as exc:
        logger.exception("URL crawl failed for %s", url)
        _push_event(job_id, "Failed", str(exc)[:120], status="error")
        _update_job(job_id, status="failed", stage="Failed", error=str(exc))
