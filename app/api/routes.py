import json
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
    INGEST_JOBS,
    SUPPORTED_EXTENSIONS,
    create_job,
    process_file_job,
    process_url_job,
)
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
    background_tasks.add_task(process_url_job, job.job_id, url_str, req.replace_existing)
    return job


@router.get("/ingest/status/{job_id}", response_model=IngestJobResponse)
async def get_ingest_status(job_id: str):
    job = INGEST_JOBS.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Job '{job_id}' not found.")
    return job


@router.get("/documents", response_model=list[DocumentInfo])
async def list_documents():
    store = get_vector_store()
    return store.list_documents()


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

    history: list[ThreadMessage] = []
    for msg in raw_messages:
        content = msg.content if isinstance(msg.content, str) else str(msg.content)
        if isinstance(msg, HumanMessage):
            history.append(ThreadMessage(role="user", content=content))
        elif isinstance(msg, AIMessage) and content:
            history.append(ThreadMessage(role="assistant", content=content))

    return ThreadHistoryResponse(thread_id=thread_id, messages=history)
