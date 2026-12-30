from typing import Literal, Optional
from pydantic import BaseModel, Field, HttpUrl


class IngestUrlRequest(BaseModel):
    url: HttpUrl
    replace_existing: bool = False
    # 0 = dynamic full-site crawl (safety ceilings enforced internally)
    max_pages: int = Field(default=0, ge=0, le=500)
    max_depth: int = Field(default=0, ge=0, le=10)
    max_images: int = Field(default=0, ge=0, le=1000)


class IngestEvent(BaseModel):
    time: str
    label: str
    detail: str = ""
    status: Literal["running", "done", "warn", "error"] = "running"


class IngestJobResponse(BaseModel):
    job_id: str
    status: Literal["queued", "parsing", "captioning", "indexing", "completed", "failed"]
    stage: str = ""
    progress: int = 0
    source: str
    doc_id: Optional[str] = None
    chunks_added: int = 0
    text_chunks: int = 0
    table_chunks: int = 0
    image_chunks: int = 0
    tables_found: int = 0
    images_found: int = 0
    events: list[IngestEvent] = Field(default_factory=list)
    chunk_previews: list[dict] = Field(default_factory=list)
    duplicate: bool = False
    error: Optional[str] = None
    created_at: str
    updated_at: str


class DocumentInfo(BaseModel):
    doc_id: str
    source: str
    source_type: str
    file_hash: str = ""
    chunk_count: int
    text_chunks: int = 0
    table_chunks: int = 0
    image_chunks: int = 0
    preview_url: Optional[str] = None
    created_at: str = ""


class Citation(BaseModel):
    index: int
    source_type: Literal["document", "web"]
    chunk_type: Literal["text", "table", "image", "web"]
    title: str
    url: Optional[str] = None
    image_url: Optional[str] = None
    table_image_url: Optional[str] = None
    page: Optional[int] = None
    score: Optional[float] = None
    snippet: str


class ChatRequest(BaseModel):
    query: str = Field(..., min_length=1, max_length=8000)
    thread_id: str = Field(default="default", min_length=1, max_length=128)
    doc_ids: Optional[list[str]] = None


class ChatResponse(BaseModel):
    answer: str
    route: str
    thread_id: str
    citations: list[Citation] = Field(default_factory=list)
    timings_ms: dict[str, float] = Field(default_factory=dict)


class TraceStep(BaseModel):
    node: str
    label: str
    detail: str = ""


class ThreadMessage(BaseModel):
    role: Literal["user", "assistant"]
    content: str
    trace_steps: list[TraceStep] = Field(default_factory=list)
    duration_ms: Optional[float] = None
    route: Optional[str] = None
    citations: list[Citation] = Field(default_factory=list)


class ThreadSummary(BaseModel):
    thread_id: str
    title: str
    message_count: int = 0
    pinned: bool = False


class ThreadUpdateRequest(BaseModel):
    title: Optional[str] = Field(default=None, min_length=1, max_length=120)
    pinned: Optional[bool] = None


class ThreadHistoryResponse(BaseModel):
    thread_id: str
    messages: list[ThreadMessage] = Field(default_factory=list)
