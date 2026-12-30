from typing import Annotated, Any, Literal, Optional, TypedDict
from langchain_core.messages import AnyMessage
from langgraph.graph.message import add_messages


class AgentState(TypedDict):
    """Shared state passed between LangGraph nodes."""

    messages: Annotated[list[AnyMessage], add_messages]
    original_query: str
    query: str
    doc_ids: Optional[list[str]]
    route: Literal["vectorstore", "sql_query", "web_search", "direct"]
    retrieved_docs: list[dict[str, Any]]
    citations: list[dict[str, Any]]
    rewrite_count: int
    has_relevant_docs: bool
    timings_ms: dict[str, float]
