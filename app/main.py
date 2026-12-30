import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import FastAPI
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from app.api.routes import router as api_router
from app.config import get_settings
from app.graph.workflow import graph_manager
from app.services.vectorstore import get_vector_store

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent.parent / "static"


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()

    if settings.langchain_tracing_v2 and settings.langchain_api_key:
        os.environ["LANGCHAIN_TRACING_V2"] = "true"
        os.environ["LANGCHAIN_API_KEY"] = settings.langchain_api_key
        os.environ["LANGCHAIN_PROJECT"] = settings.langchain_project

    logger.info("Initializing HybridVectorStore (ChromaDB + bm25s weighted RRF)...")
    get_vector_store()

    try:
        from app.services.tabular import get_tabular_store

        added = get_tabular_store().sync_existing_files()
        if added:
            logger.info("Synced %d existing spreadsheet sheet(s) into DuckDB.", added)
    except Exception as exc:
        logger.warning("DuckDB sync skipped: %s", exc)

    try:
        from app.services.job_store import get_job_store

        interrupted = get_job_store().mark_interrupted_jobs_failed()
        if interrupted:
            logger.info("Marked %d interrupted ingestion job(s) as failed.", interrupted)
    except Exception as exc:
        logger.warning("Job store startup check skipped: %s", exc)

    logger.info("Starting LangGraph workflow with AsyncSqliteSaver...")
    await graph_manager.startup()

    yield

    logger.info("Shutting down LangGraph SQLite connection...")
    await graph_manager.shutdown()


app = FastAPI(
    title="Poneglyph — Multimodal Agentic RAG",
    description="FastAPI + LangChain + LangGraph + ChromaDB + bm25s + FlashRank + Docling + pikepdf + Groq",
    version="2.0.0",
    lifespan=lifespan,
)

app.include_router(api_router)

# Serve extracted table snapshots & figure/uploaded images for side-by-side Evidence Panel previews
settings = get_settings()
app.mount("/data/images", StaticFiles(directory=str(settings.images_dir)), name="data-images")

if STATIC_DIR.exists():
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/", include_in_schema=False)
async def serve_ui():
    return FileResponse(STATIC_DIR / "index.html")
