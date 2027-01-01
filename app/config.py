from functools import lru_cache
from pathlib import Path
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Application settings loaded from environment variables / .env file."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Groq API
    groq_api_key: str = ""
    groq_chat_model: str = "openai/gpt-oss-120b"
    groq_fast_model: str = "openai/gpt-oss-20b"
    groq_vision_model: str = "meta-llama/llama-4-scout-17b-16e-instruct"

    # Gemini API (optional — used for high-accuracy Vision OCR & fallback)
    gemini_api_key: str = ""
    gemini_model: str = "gemini-3.6-flash"
    gemini_fast_model: str = "gemini-3.5-flash-lite"

    # Embeddings & Reranker
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    reranker_provider: str = "flashrank"  # flashrank | bge | none
    bge_reranker_model: str = "BAAI/bge-reranker-v2-m3"

    # Chunking, Summaries & Retrieval
    chunk_size: int = 900
    chunk_overlap: int = 150
    hybrid_top_k: int = 15
    rrf_alpha: float = 0.5  # 1.0 = pure semantic, 0.0 = pure BM25
    rerank_top_n: int = 5
    ai_chunk_summaries: bool = True
    max_history_messages: int = 10
    max_context_chars: int = 18000
    max_rewrite_attempts: int = 2

    # Storage
    data_dir: Path = Path("./data")
    chroma_collection: str = "poneglyph_docs"

    # Optional LangSmith
    langchain_tracing_v2: bool = False
    langchain_api_key: str = ""
    langchain_project: str = "poneglyph-rag"

    @property
    def chroma_dir(self) -> Path:
        return self.data_dir / "chroma"

    @property
    def images_dir(self) -> Path:
        return self.data_dir / "images"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def files_dir(self) -> Path:
        return self.data_dir / "files"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def checkpoints_db(self) -> Path:
        return self.data_dir / "checkpoints.db"

    @property
    def jobs_db(self) -> Path:
        return self.data_dir / "jobs.db"

    @property
    def bm25_dir(self) -> Path:
        return self.data_dir / "bm25_index"

    def ensure_dirs(self) -> None:
        for path in (
            self.data_dir,
            self.chroma_dir,
            self.images_dir,
            self.uploads_dir,
            self.files_dir,
            self.cache_dir,
            self.bm25_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    settings = Settings()
    settings.ensure_dirs()
    return settings
