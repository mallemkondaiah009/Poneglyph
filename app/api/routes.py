import asyncio
import csv
import io
import json
import shutil
import subprocess
import uuid
from pathlib import Path
from typing import AsyncGenerator
from fastapi import APIRouter, BackgroundTasks, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, StreamingResponse
from langchain_core.messages import AIMessage, HumanMessage
from app.config import get_settings
from app.graph.workflow import graph_manager
from app.models.schemas import (
    ChatRequest,
    ChatResponse,
    Citation,
    DocumentInfo,
    IngestJobResponse,
    IngestUrlRequest,
    ThreadHistoryResponse,
    ThreadMessage,
    ThreadSummary,
    ThreadUpdateRequest,
)
from app.services.ingestion import (
    SUPPORTED_EXTENSIONS,
    create_job,
    get_job,
    process_file_job,
    process_url_job,
    subscribe_job,
    unsubscribe_job,
)
from app.services.job_store import get_job_store
from app.services.vectorstore import get_vector_store
from app.services.vision import strip_think_tags

router = APIRouter(prefix="/api", tags=["rag"])


def _initial_graph_state(req: ChatRequest) -> dict:
    return {
        "messages": [HumanMessage(content=req.query)],
        "original_query": req.query,
        "query": req.query,
        "doc_ids": req.doc_ids or None,
        "route": "direct",
        "retrieved_docs": [],
        "citations": [],
        "rewrite_count": 0,
        "has_relevant_docs": False,
        "timings_ms": {},
    }


def _require_groq_key() -> None:
    settings = get_settings()
    if not settings.groq_api_key or settings.groq_api_key == "your_groq_api_key_here":
        raise HTTPException(
            status_code=400,
            detail="GROQ_API_KEY is not configured. Add it to your .env file and restart.",
        )


@router.get("/health")
async def health_check():
    settings = get_settings()
    store = get_vector_store()
    has_key = bool(settings.groq_api_key and settings.groq_api_key != "your_groq_api_key_here")
    return {
        "status": "ok",
        "groq_configured": has_key,
        "chat_model": settings.groq_chat_model,
        "fast_model": settings.groq_fast_model,
        "vision_model": settings.groq_vision_model,
        "reranker": settings.reranker_provider,
        "rrf_alpha": settings.rrf_alpha,
        "ai_chunk_summaries": settings.ai_chunk_summaries,
        "indexed_documents": len(store.list_documents()),
    }


@router.post("/ingest/file", response_model=IngestJobResponse)
async def ingest_file(
    background_tasks: BackgroundTasks,
    file: UploadFile = File(...),
    replace_existing: bool = Form(False),
):
    filename = file.filename or "upload"
    ext = Path(filename).suffix.lower()
    if ext not in SUPPORTED_EXTENSIONS:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '{ext}'. Supported: {sorted(SUPPORTED_EXTENSIONS)}",
        )

    settings = get_settings()
    tmp_path = settings.uploads_dir / f"{uuid.uuid4().hex}_{Path(filename).name}"
    content = await file.read()
    tmp_path.write_bytes(content)

    job = create_job(source=filename)
    background_tasks.add_task(process_file_job, job.job_id, tmp_path, filename, replace_existing)
    return job


@router.post("/ingest/url", response_model=IngestJobResponse)
async def ingest_url(req: IngestUrlRequest, background_tasks: BackgroundTasks):
    url_str = str(req.url)
    job = create_job(source=url_str)
    background_tasks.add_task(
        process_url_job,
        job.job_id,
        url_str,
        req.replace_existing,
        req.max_pages,
        req.max_depth,
        req.max_images,
    )
    return job


@router.get("/ingest/status/{job_id}", response_model=IngestJobResponse)
async def get_ingest_status(job_id: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")
    return job


@router.get("/ingest/jobs", response_model=list[IngestJobResponse])
async def list_ingest_jobs(limit: int = 30):
    return get_job_store().list_jobs(limit=limit)


@router.get("/ingest/stream/{job_id}")
async def stream_ingest_status(job_id: str):
    job = get_job(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")

    async def event_generator() -> AsyncGenerator[str, None]:
        loop = asyncio.get_running_loop()
        q = subscribe_job(job_id, loop)
        try:
            # Always send current snapshot immediately (covers finished jobs & reconnects)
            current = get_job(job_id)
            if current is not None:
                yield f"data: {current.model_dump_json()}\n\n"
                if current.status in ("completed", "failed"):
                    return

            while True:
                try:
                    payload = await asyncio.wait_for(q.get(), timeout=15.0)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                    continue
                yield f"data: {payload}\n\n"
                if '"status":"completed"' in payload or '"status": "completed"' in payload or '"status":"failed"' in payload or '"status": "failed"' in payload:
                    return
        finally:
            unsubscribe_job(job_id, loop, q)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/documents", response_model=list[DocumentInfo])
async def list_documents():
    store = get_vector_store()
    return store.list_documents()


def _convert_office_to_pdf(source_path: Path, out_pdf: Path) -> bool:
    """Convert .pptx / .docx to an exact pixel-perfect PDF using LibreOffice or MS Office COM."""
    out_pdf.parent.mkdir(parents=True, exist_ok=True)
    if out_pdf.exists() and out_pdf.stat().st_size > 0:
        return True

    ext = source_path.suffix.lower()

    # 1. Try LibreOffice headless if available (cross-platform)
    soffice = shutil.which("soffice")
    if soffice:
        try:
            subprocess.run(
                [soffice, "--headless", "--convert-to", "pdf", "--outdir", str(out_pdf.parent), str(source_path)],
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=90,
            )
            generated = out_pdf.parent / f"{source_path.stem}.pdf"
            if generated.exists():
                generated.rename(out_pdf)
                return True
        except Exception:
            pass

    # 2. Windows: Microsoft PowerPoint / Word COM (via pywin32) for 100% exact visual rendering
    try:
        import pythoncom
        import win32com.client

        pythoncom.CoInitialize()
        try:
            abs_src = str(source_path.resolve())
            abs_out = str(out_pdf.resolve())
            if ext == ".pptx":
                app = win32com.client.DispatchEx("PowerPoint.Application")
                pres = None
                try:
                    pres = app.Presentations.Open(abs_src, WithWindow=False, ReadOnly=True)
                    # 32 = ppSaveAsPDF
                    pres.SaveAs(abs_out, 32)
                finally:
                    if pres is not None:
                        pres.Close()
                    app.Quit()
                return out_pdf.exists() and out_pdf.stat().st_size > 0
            elif ext == ".docx":
                word = win32com.client.DispatchEx("Word.Application")
                word.Visible = False
                doc = None
                try:
                    doc = word.Documents.Open(abs_src, ReadOnly=True)
                    # 17 = wdFormatPDF
                    doc.SaveAs(abs_out, FileFormat=17)
                finally:
                    if doc is not None:
                        doc.Close(False)
                    word.Quit()
                return out_pdf.exists() and out_pdf.stat().st_size > 0
            elif ext in (".xlsx", ".xls"):
                excel = win32com.client.DispatchEx("Excel.Application")
                excel.Visible = False
                excel.DisplayAlerts = False
                wb = None
                try:
                    wb = excel.Workbooks.Open(abs_src, ReadOnly=True)
                    # Fit wide sheets cleanly to 1 page wide in landscape for crisp reading
                    for ws in wb.Worksheets:
                        try:
                            ws.PageSetup.Orientation = 2  # xlLandscape
                            ws.PageSetup.Zoom = False
                            ws.PageSetup.FitToPagesWide = 1
                            ws.PageSetup.FitToPagesTall = False
                        except Exception:
                            pass
                    # 0 = xlTypePDF
                    wb.ExportAsFixedFormat(0, abs_out)
                finally:
                    if wb is not None:
                        wb.Close(False)
                    excel.Quit()
                return out_pdf.exists() and out_pdf.stat().st_size > 0
        finally:
            pythoncom.CoUninitialize()
    except Exception:
        return False
    return False


@router.get("/documents/{doc_id}/thumbnail")
async def get_document_thumbnail(doc_id: str):
    """Render and cache a real Page 1 / Slide 1 PNG thumbnail for PDF, PPTX, DOCX, or images."""
    settings = get_settings()
    thumb_path = settings.data_dir / "previews" / f"{doc_id}_thumb.png"
    thumb_path.parent.mkdir(parents=True, exist_ok=True)
    if thumb_path.exists() and thumb_path.stat().st_size > 0:
        return FileResponse(path=thumb_path, media_type="image/png", content_disposition_type="inline")

    matches = list(settings.files_dir.glob(f"{doc_id}_*"))
    if not matches:
        raise HTTPException(status_code=404, detail="Original file not found.")
    target = matches[0]
    ext = target.suffix.lower()

    if ext in (".png", ".jpg", ".jpeg", ".webp", ".bmp", ".tiff"):
        return FileResponse(path=target, content_disposition_type="inline")

    def _render_pdf_page1(pdf_file: Path, out_png: Path) -> bool:
        try:
            import pypdfium2 as pdfium

            pdf = pdfium.PdfDocument(str(pdf_file))
            try:
                page = pdf[0]
                bitmap = page.render(scale=1.2)
                pil_img = bitmap.to_pil()
                pil_img.save(out_png, format="PNG")
            finally:
                pdf.close()
            return out_png.exists() and out_png.stat().st_size > 0
        except Exception:
            return False

    if ext == ".pdf":
        ok = await asyncio.to_thread(_render_pdf_page1, target, thumb_path)
        if ok:
            return FileResponse(path=thumb_path, media_type="image/png", content_disposition_type="inline")

    if ext in (".pptx", ".docx"):
        preview_pdf = settings.data_dir / "previews" / f"{doc_id}.pdf"
        converted = await asyncio.to_thread(_convert_office_to_pdf, target, preview_pdf)
        if converted:
            ok = await asyncio.to_thread(_render_pdf_page1, preview_pdf, thumb_path)
            if ok:
                return FileResponse(path=thumb_path, media_type="image/png", content_disposition_type="inline")

    raise HTTPException(status_code=404, detail="Thumbnail unavailable.")


@router.get("/documents/{doc_id}/preview.pdf")
async def get_document_preview_pdf(doc_id: str):
    """Serve cached exact PDF rendering for Office documents (.pptx, .docx)."""
    settings = get_settings()
    pdf_path = settings.data_dir / "previews" / f"{doc_id}.pdf"
    if not pdf_path.exists():
        raise HTTPException(status_code=404, detail="Rendered PDF preview not found.")
    return FileResponse(path=pdf_path, media_type="application/pdf", content_disposition_type="inline")


@router.get("/documents/{doc_id}/preview")
async def get_document_preview(doc_id: str):
    """Return structured in-app preview data for Excel, CSV, DOCX, PPTX, and text files."""
    settings = get_settings()
    matches = list(settings.files_dir.glob(f"{doc_id}_*"))
    if not matches:
        raise HTTPException(
            status_code=404,
            detail="Original file not available for this document.",
        )
    target = matches[0]
    ext = target.suffix.lower()
    display_name = target.name.split("_", 1)[1] if "_" in target.name else target.name

    if ext == ".xlsx":
        from openpyxl import load_workbook

        wb = load_workbook(target, data_only=True, read_only=True)
        sheets = []
        for sheet_name in wb.sheetnames:
            ws = wb[sheet_name]
            rows = []
            for r_idx, row in enumerate(ws.iter_rows(values_only=True)):
                if r_idx >= 500:
                    break
                vals = ["" if v is None else str(v) for v in row]
                # Trim trailing empty cells per row
                while vals and vals[-1] == "":
                    vals.pop()
                if vals:
                    rows.append(vals)
            max_cols = max((len(r) for r in rows), default=0)
            padded = [r + [""] * (max_cols - len(r)) for r in rows]
            sheets.append({"name": sheet_name, "rows": padded, "truncated": ws.max_row and ws.max_row > 500})
        wb.close()
        return {"type": "sheets", "filename": display_name, "sheets": sheets}

    if ext == ".csv":
        raw_text = target.read_text(encoding="utf-8", errors="replace")
        rows = list(csv.reader(io.StringIO(raw_text)))[:500]
        max_cols = max((len(r) for r in rows), default=0)
        padded = [r + [""] * (max_cols - len(r)) for r in rows]
        return {
            "type": "sheets",
            "filename": display_name,
            "sheets": [{"name": display_name, "rows": padded, "truncated": False}],
        }

    if ext == ".docx":
        preview_pdf = settings.data_dir / "previews" / f"{doc_id}.pdf"
        if await asyncio.to_thread(_convert_office_to_pdf, target, preview_pdf):
            return {"type": "pdf", "filename": display_name, "url": f"/api/documents/{doc_id}/preview.pdf"}

        from docx import Document as DocxDocument

        doc = DocxDocument(target)
        blocks = []
        for p in doc.paragraphs:
            if p.text.strip():
                blocks.append({"kind": "heading" if p.style.name.startswith("Heading") else "p", "text": p.text})
        for tbl in doc.tables:
            t_rows = [[c.text.strip() for c in r.cells] for r in tbl.rows]
            if t_rows:
                blocks.append({"kind": "table", "rows": t_rows})
        return {"type": "docx", "filename": display_name, "blocks": blocks}

    if ext == ".pptx":
        preview_pdf = settings.data_dir / "previews" / f"{doc_id}.pdf"
        if await asyncio.to_thread(_convert_office_to_pdf, target, preview_pdf):
            return {"type": "pdf", "filename": display_name, "url": f"/api/documents/{doc_id}/preview.pdf"}

        from pptx import Presentation

        prs = Presentation(target)
        slides = []
        for idx, slide in enumerate(prs.slides, start=1):
            texts = []
            tables = []
            for shape in slide.shapes:
                if shape.has_text_frame:
                    t = shape.text_frame.text.strip()
                    if t:
                        texts.append(t)
                if shape.has_table:
                    t_rows = [[c.text.strip() for c in r.cells] for r in shape.table.rows]
                    if t_rows:
                        tables.append(t_rows)
            slides.append({"number": idx, "texts": texts, "tables": tables})
        return {"type": "pptx", "filename": display_name, "slides": slides}

    if ext in (".md", ".txt", ".json", ".html", ".htm"):
        text = target.read_text(encoding="utf-8", errors="replace")
        if ext == ".json":
            try:
                text = json.dumps(json.loads(text), indent=2, ensure_ascii=False)
            except Exception:
                pass
        return {"type": "text", "ext": ext, "filename": display_name, "content": text[:100000]}

    return {"type": "native", "filename": display_name, "url": f"/api/documents/{doc_id}/file"}


@router.get("/documents/{doc_id}/file")
async def get_document_file(doc_id: str):
    """Serve the original uploaded file (PDF/image/etc.) inline for full preview."""
    settings = get_settings()
    matches = list(settings.files_dir.glob(f"{doc_id}_*"))
    if not matches:
        raise HTTPException(
            status_code=404,
            detail="Original file not available for this document. Re-upload it to enable full PDF preview.",
        )
    target = matches[0]
    display_name = target.name.split("_", 1)[1] if "_" in target.name else target.name
    return FileResponse(
        path=target,
        filename=display_name,
        content_disposition_type="inline",
    )


@router.delete("/documents/{doc_id}")
async def delete_document(doc_id: str):
    store = get_vector_store()
    deleted_chunks = store.delete_document(doc_id)
    if deleted_chunks == 0:
        raise HTTPException(status_code=404, detail=f"Document '{doc_id}' not found.")
    return {"deleted": True, "doc_id": doc_id, "chunks_removed": deleted_chunks}


@router.post("/chat", response_model=ChatResponse)
async def chat(req: ChatRequest):
    _require_groq_key()
    if graph_manager.graph is None:
        raise HTTPException(status_code=503, detail="LangGraph workflow not initialized.")

    config = {"configurable": {"thread_id": req.thread_id}}
    result = await graph_manager.graph.ainvoke(_initial_graph_state(req), config=config)

    messages = result.get("messages") or []
    answer = ""
    if messages:
        last = messages[-1]
        raw = last.content if isinstance(last.content, str) else str(last.content)
        answer = strip_think_tags(raw)

    citations = [Citation(**c) for c in (result.get("citations") or [])]
    return ChatResponse(
        answer=answer,
        route=result.get("route", "direct"),
        thread_id=req.thread_id,
        citations=citations,
        timings_ms=result.get("timings_ms") or {},
    )


def _sse_event(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


@router.post("/chat/stream")
async def chat_stream(req: ChatRequest):
    _require_groq_key()
    if graph_manager.graph is None:
        raise HTTPException(status_code=503, detail="LangGraph workflow not initialized.")

    NODE_LABELS = {
        "router": "Route query",
        "sql_query": "Query spreadsheet (DuckDB SQL)",
        "retrieve": "Hybrid search + FlashRank rerank",
        "grade_documents": "Grade chunk relevance",
        "rewrite_query": "Rewrite query",
        "web_search": "Web search (DuckDuckGo)",
        "generate": "Generate grounded answer",
    }

    async def event_generator() -> AsyncGenerator[str, None]:
        config = {"configurable": {"thread_id": req.thread_id}}
        final_route = "direct"
        final_citations: list[dict] = []
        final_timings: dict[str, float] = {}
        trace_steps: list[dict] = []
        in_think_block = False

        try:
            async for event in graph_manager.graph.astream_events(
                _initial_graph_state(req),
                config=config,
                version="v2",
            ):
                kind = event.get("event")
                name = event.get("name", "")
                meta = event.get("metadata") or {}
                node_name = meta.get("langgraph_node")

                if kind == "on_chain_start" and name in NODE_LABELS:
                    yield _sse_event(
                        "status",
                        {"node": name, "phase": "start", "label": NODE_LABELS[name], "detail": ""},
                    )

                elif kind == "on_chain_end" and name in NODE_LABELS:
                    output = event.get("data", {}).get("output")
                    detail = ""
                    if isinstance(output, dict):
                        if "route" in output:
                            final_route = output["route"]
                            if name == "router":
                                detail = final_route.replace("_", " ")
                        if name == "retrieve" and "retrieved_docs" in output:
                            detail = f"{len(output['retrieved_docs'])} top chunks"
                        if name == "grade_documents" and "retrieved_docs" in output:
                            detail = f"{len(output['retrieved_docs'])} relevant"
                        if name == "rewrite_query" and "query" in output:
                            detail = str(output["query"])[:48]
                        if name == "web_search" and "retrieved_docs" in output:
                            detail = f"{len(output['retrieved_docs'])} results"
                        if "citations" in output:
                            final_citations = output["citations"]
                            yield _sse_event("citations", {"citations": final_citations})
                        if "timings_ms" in output:
                            final_timings = output["timings_ms"]
                    trace_steps.append(
                        {"node": name, "label": NODE_LABELS[name], "detail": detail}
                    )
                    yield _sse_event(
                        "status",
                        {"node": name, "phase": "done", "label": NODE_LABELS[name], "detail": detail},
                    )

                elif kind == "on_chat_model_stream" and node_name == "generate":
                    chunk = event.get("data", {}).get("chunk")
                    if chunk is not None and getattr(chunk, "content", None):
                        token = chunk.content if isinstance(chunk.content, str) else str(chunk.content)
                        # Filter out <think>...</think> reasoning blocks on the fly
                        if "<think>" in token:
                            in_think_block = True
                            token = token.split("<think>", 1)[0]
                        if "</think>" in token:
                            in_think_block = False
                            token = token.split("</think>", 1)[1]
                        if in_think_block:
                            continue
                        if token:
                            yield _sse_event("token", {"token": token})

            total_ms = float(sum(final_timings.values())) if final_timings else 0.0
            try:
                snap = await graph_manager.graph.aget_state(config)
                msgs = (snap.values or {}).get("messages", []) if snap else []
                assistant_count = sum(
                    1
                    for m in msgs
                    if isinstance(m, AIMessage)
                    and (m.content if isinstance(m.content, str) else str(m.content))
                )
                if assistant_count > 0:
                    await graph_manager.save_message_trace(
                        thread_id=req.thread_id,
                        msg_index=assistant_count - 1,
                        steps=trace_steps,
                        duration_ms=total_ms,
                        route=final_route,
                        citations=final_citations,
                    )
            except Exception:
                pass

            yield _sse_event(
                "done",
                {
                    "route": final_route,
                    "thread_id": req.thread_id,
                    "citations": final_citations,
                    "timings_ms": final_timings,
                },
            )
        except Exception as exc:
            yield _sse_event("error", {"detail": str(exc)})

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/threads", response_model=list[ThreadSummary])
async def list_threads():
    if graph_manager.graph is None:
        raise HTTPException(status_code=503, detail="LangGraph workflow not initialized.")
    items = await graph_manager.list_threads()
    return [ThreadSummary(**t) for t in items]


@router.patch("/threads/{thread_id}")
async def update_thread(thread_id: str, req: ThreadUpdateRequest):
    if graph_manager.graph is None:
        raise HTTPException(status_code=503, detail="LangGraph workflow not initialized.")
    if req.title is None and req.pinned is None:
        raise HTTPException(status_code=400, detail="Provide title or pinned to update.")
    return await graph_manager.update_thread_meta(thread_id, title=req.title, pinned=req.pinned)


@router.delete("/threads/{thread_id}")
async def delete_thread(thread_id: str):
    if graph_manager.graph is None:
        raise HTTPException(status_code=503, detail="LangGraph workflow not initialized.")
    deleted = await graph_manager.delete_thread(thread_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Thread '{thread_id}' not found.")
    return {"deleted": True, "thread_id": thread_id}


@router.get("/threads/{thread_id}/history", response_model=ThreadHistoryResponse)
async def get_thread_history(thread_id: str):
    if graph_manager.graph is None:
        raise HTTPException(status_code=503, detail="LangGraph workflow not initialized.")

    config = {"configurable": {"thread_id": thread_id}}
    snapshot = await graph_manager.graph.aget_state(config)
    raw_messages = (snapshot.values or {}).get("messages", []) if snapshot else []

    traces = await graph_manager.get_thread_traces(thread_id)
    history: list[ThreadMessage] = []
    assistant_idx = 0
    for msg in raw_messages:
        content = msg.content if isinstance(msg.content, str) else str(msg.content)
        if isinstance(msg, HumanMessage):
            history.append(ThreadMessage(role="user", content=content))
        elif isinstance(msg, AIMessage) and content:
            meta = traces.get(assistant_idx, {})
            history.append(
                ThreadMessage(
                    role="assistant",
                    content=content,
                    trace_steps=meta.get("trace_steps", []),
                    duration_ms=meta.get("duration_ms"),
                    route=meta.get("route") or None,
                    citations=meta.get("citations", []),
                )
            )
            assistant_idx += 1

    return ThreadHistoryResponse(thread_id=thread_id, messages=history)
