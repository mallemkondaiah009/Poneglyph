import asyncio
import logging
import time
from functools import lru_cache
from typing import Any, Literal
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage
from langchain_groq import ChatGroq
from pydantic import BaseModel, Field
from app.config import get_settings
from app.graph.prompts import (
    GRADER_SYSTEM_PROMPT,
    GENERATOR_SYSTEM_PROMPT,
    REWRITER_SYSTEM_PROMPT,
    ROUTER_SYSTEM_PROMPT,
    SQL_SYSTEM_PROMPT,
)
from app.graph.state import AgentState
from app.services.reranker import rerank_documents
from app.services.tabular import get_tabular_store
from app.services.vectorstore import get_vector_store
from app.services.vision import strip_think_tags

logger = logging.getLogger(__name__)


class RouteDecision(BaseModel):
    route: Literal["vectorstore", "sql_query", "web_search", "direct"] = Field(
        description="The chosen execution route for the query."
    )


class SqlQueryDecision(BaseModel):
    sql: str = Field(description="A single read-only DuckDB SQL query (SELECT or WITH).")


class BatchGradeDecision(BaseModel):
    relevant_indices: list[int] = Field(
        default_factory=list,
        description="1-based indices of chunks that are useful for answering the question.",
    )


@lru_cache
def _fast_llm() -> ChatGroq:
    settings = get_settings()
    return ChatGroq(
        model=settings.groq_fast_model,
        api_key=settings.groq_api_key,
        temperature=0.0,
        max_retries=0,
    )


@lru_cache
def _chat_llm() -> ChatGroq:
    settings = get_settings()
    return ChatGroq(
        model=settings.groq_chat_model,
        api_key=settings.groq_api_key,
        temperature=0.0,
        max_retries=1,
    )


def _record_timing(state: AgentState, node_name: str, start_ts: float) -> dict[str, float]:
    timings = dict(state.get("timings_ms") or {})
    elapsed = round((time.perf_counter() - start_ts) * 1000, 1)
    timings[node_name] = round(timings.get(node_name, 0.0) + elapsed, 1)
    return timings


def _build_citations(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Build UI citation cards deduplicated by unique table/image/URL asset.

    All underlying split chunks remain in retrieved_docs for LLM generation accuracy,
    while the Sources drawer shows one clean card per unique Table, Figure, or Web URL.
    """
    citations: list[dict[str, Any]] = []
    seen_assets: set[str] = set()

    for item in docs:
        meta = item.get("metadata") or {}
        is_web = meta.get("source_type") == "web" and not meta.get("doc_id")
        chunk_type = "web" if is_web else meta.get("chunk_type", "text")

        # Deduplicate split table chunks sharing the same snapshot, duplicate figures, or URLs
        asset_key: str | None = None
        if meta.get("table_image_url"):
            asset_key = f"tbl:{meta['table_image_url']}"
        elif meta.get("image_url"):
            asset_key = f"img:{meta['image_url']}"
        elif is_web and meta.get("url"):
            asset_key = f"web:{meta['url']}"

        if asset_key:
            if asset_key in seen_assets:
                continue
            seen_assets.add(asset_key)

        snippet = item.get("content", "")
        if len(snippet) > 1000:
            snippet = snippet[:1000].rstrip() + "..."
        citations.append(
            {
                "index": len(citations) + 1,
                "source_type": "web" if is_web else "document",
                "chunk_type": chunk_type if chunk_type in ("text", "table", "image", "web") else "text",
                "title": meta.get("source") or meta.get("title") or "Untitled Source",
                "url": meta.get("url"),
                "image_url": meta.get("image_url"),
                "table_image_url": meta.get("table_image_url"),
                "page": meta.get("page"),
                "score": item.get("score"),
                "snippet": snippet,
            }
        )
    return citations


async def router_node(state: AgentState) -> dict[str, Any]:
    """Classify the user query into vectorstore, sql_query, web_search, or direct."""
    t0 = time.perf_counter()
    query = state["query"]
    doc_ids = state.get("doc_ids")
    store = get_vector_store()
    has_docs = len(store.list_documents()) > 0
    tables = get_tabular_store().list_tables(doc_ids)
    has_tables = len(tables) > 0
    table_list = ", ".join(
        f'"{t["table_name"]}" ({t["source"]} / {t["sheet_name"]}, {t["row_count"]} rows)'
        for t in tables[:10]
    ) or "None"

    try:
        structured_llm = _fast_llm().with_structured_output(RouteDecision)
        prompt = ROUTER_SYSTEM_PROMPT.format(
            has_docs=has_docs,
            has_tables=has_tables,
            table_list=table_list,
        )
        decision: RouteDecision = await structured_llm.ainvoke(
            [SystemMessage(content=prompt), HumanMessage(content=query)]
        )
        route = decision.route
        if route == "sql_query" and not has_tables:
            route = "vectorstore" if has_docs else "direct"
        if route == "vectorstore" and not has_docs:
            route = "web_search"
        if doc_ids and route in ("web_search", "direct"):
            route = "vectorstore"
    except Exception as exc:
        logger.warning("Router failed, defaulting route: %s", exc)
        route = "vectorstore" if has_docs else "direct"

    return {
        "route": route,
        "timings_ms": _record_timing(state, "router", t0),
    }


async def sql_query_node(state: AgentState) -> dict[str, Any]:
    """Generate and execute a read-only DuckDB SQL query over indexed Excel/CSV sheets."""
    t0 = time.perf_counter()
    tabular = get_tabular_store()
    doc_ids = state.get("doc_ids")
    schema = await asyncio.to_thread(tabular.get_schema_summary, doc_ids)

    if not schema:
        return {
            "route": "vectorstore",
            "has_relevant_docs": False,
            "retrieved_docs": [],
            "citations": [],
            "timings_ms": _record_timing(state, "sql_query", t0),
        }

    try:
        planner = _fast_llm().with_structured_output(SqlQueryDecision)
        decision: SqlQueryDecision = await planner.ainvoke(
            [
                SystemMessage(content=SQL_SYSTEM_PROMPT),
                HumanMessage(content=f"Schemas:\n{schema}\n\nQuestion: {state['original_query']}"),
            ]
        )
        res = await asyncio.to_thread(tabular.run_sql_query, decision.sql)
        content = (
            f"SQL executed on spreadsheet data:\n```sql\n{res['sql']}\n```\n\n"
            f"Result ({res['row_count']} row(s)):\n{res['markdown']}"
        )
        docs_payload = [
            {
                "content": content,
                "metadata": {
                    "source": "DuckDB SQL Query",
                    "source_type": "document",
                    "chunk_type": "table",
                },
                "score": 1.0,
            }
        ]
        return {
            "route": "sql_query",
            "has_relevant_docs": True,
            "retrieved_docs": docs_payload,
            "citations": _build_citations(docs_payload),
            "timings_ms": _record_timing(state, "sql_query", t0),
        }
    except Exception as exc:
        logger.warning("SQL query node failed, falling back to vectorstore: %s", exc)
        return {
            "route": "vectorstore",
            "has_relevant_docs": False,
            "retrieved_docs": [],
            "citations": [],
            "timings_ms": _record_timing(state, "sql_query", t0),
        }


async def retrieve_node(state: AgentState) -> dict[str, Any]:
    """Run hybrid search (ChromaDB + bm25s weighted RRF + table/figure boost) + reranking."""
    t0 = time.perf_counter()
    settings = get_settings()
    store = get_vector_store()

    candidates = await asyncio.to_thread(
        store.hybrid_search,
        state["query"],
        settings.hybrid_top_k,
        state.get("doc_ids"),
    )
    reranked = await asyncio.to_thread(
        rerank_documents,
        state["query"],
        candidates,
        settings.rerank_top_n,
    )

    docs_payload = [
        {
            "content": doc.page_content,
            "metadata": dict(doc.metadata),
            "score": round(float(score), 4),
        }
        for doc, score in reranked
    ]
    return {
        "retrieved_docs": docs_payload,
        "timings_ms": _record_timing(state, "retrieve", t0),
    }


async def grade_documents_node(state: AgentState) -> dict[str, Any]:
    """Grade all retrieved chunks in a SINGLE batched Groq call (avoids 429 rate-limit storms)."""
    t0 = time.perf_counter()
    docs = state.get("retrieved_docs") or []
    if not docs:
        return {
            "has_relevant_docs": False,
            "citations": [],
            "timings_ms": _record_timing(state, "grade", t0),
        }

    blocks = []
    for idx, item in enumerate(docs, start=1):
        preview = item["content"][:900].replace("\n", " ")
        blocks.append(f"[{idx}] {preview}")

    prompt = (
        f"Question: {state['original_query']}\n\n"
        "Candidate chunks:\n" + "\n\n".join(blocks) + "\n\n"
        "Return relevant_indices containing the 1-based numbers of ALL chunks useful for answering the question "
        "(or an empty list if none are relevant)."
    )

    try:
        grader = _fast_llm().with_structured_output(BatchGradeDecision)
        res: BatchGradeDecision = await grader.ainvoke(
            [SystemMessage(content=GRADER_SYSTEM_PROMPT), HumanMessage(content=prompt)]
        )
        valid = {i for i in res.relevant_indices if 1 <= i <= len(docs)}
        relevant = [d for idx, d in enumerate(docs, start=1) if idx in valid]
    except Exception as exc:
        logger.warning("Batch grader failed, keeping reranked chunks: %s", exc)
        relevant = list(docs)

    return {
        "retrieved_docs": relevant,
        "has_relevant_docs": len(relevant) > 0,
        "citations": _build_citations(relevant),
        "timings_ms": _record_timing(state, "grade", t0),
    }


async def rewrite_query_node(state: AgentState) -> dict[str, Any]:
    """Rewrite the search query when retrieved chunks are not relevant."""
    t0 = time.perf_counter()
    try:
        resp = await _fast_llm().ainvoke(
            [
                SystemMessage(content=REWRITER_SYSTEM_PROMPT),
                HumanMessage(content=state["query"]),
            ]
        )
        raw = resp.content if isinstance(resp.content, str) else str(resp.content)
        new_query = strip_think_tags(raw)
    except Exception as exc:
        logger.warning("Query rewrite failed: %s", exc)
        new_query = state["query"]

    return {
        "query": new_query or state["query"],
        "rewrite_count": state.get("rewrite_count", 0) + 1,
        "timings_ms": _record_timing(state, "rewrite", t0),
    }


async def web_search_node(state: AgentState) -> dict[str, Any]:
    """Search the web via DuckDuckGo and attach results as context + citations."""
    t0 = time.perf_counter()
    query = state["original_query"]

    def _ddg_search() -> list[dict[str, Any]]:
        from ddgs import DDGS

        with DDGS() as ddgs:
            return list(ddgs.text(query, max_results=5))

    web_docs: list[dict[str, Any]] = []
    try:
        results = await asyncio.to_thread(_ddg_search)
        for item in results:
            title = item.get("title") or "Web Result"
            href = item.get("href") or item.get("link") or ""
            body = item.get("body") or item.get("snippet") or ""
            if not body:
                continue
            web_docs.append(
                {
                    "content": f"{title}\n{body}",
                    "metadata": {
                        "source": title,
                        "title": title,
                        "url": href,
                        "source_type": "web",
                        "chunk_type": "web",
                    },
                    "score": None,
                }
            )
    except Exception as exc:
        logger.warning("DuckDuckGo search failed: %s", exc)

    return {
        "route": "web_search",
        "retrieved_docs": web_docs,
        "citations": _build_citations(web_docs),
        "timings_ms": _record_timing(state, "web_search", t0),
    }


async def generate_node(state: AgentState) -> dict[str, Any]:
    """Generate the final grounded answer using Groq LLM with token budget guards and <think> stripping."""
    t0 = time.perf_counter()
    settings = get_settings()
    docs = state.get("retrieved_docs") or []

    context_blocks: list[str] = []
    seen_parents: set[str] = set()
    total_chars = 0
    for idx, item in enumerate(docs, start=1):
        meta = item.get("metadata") or {}
        src = meta.get("source") or meta.get("title") or "Source"
        ctype = meta.get("chunk_type", "text")
        page_str = f" | page {meta['page']}" if meta.get("page") else ""
        header = f"[{idx}] ({ctype.upper()} | {src}{page_str})"
        # Small-to-Big: expand text child chunk to its full parent section for richer LLM context
        text_body = meta.get("parent_content") if (ctype == "text" and meta.get("parent_content")) else item["content"]
        if ctype == "text" and meta.get("parent_content"):
            sig = text_body[:240]
            if sig in seen_parents:
                continue
            seen_parents.add(sig)
        block = f"{header}\n{text_body}"
        if total_chars + len(block) > settings.max_context_chars and context_blocks:
            break
        context_blocks.append(block)
        total_chars += len(block)

    context_text = "\n\n---\n\n".join(context_blocks) if context_blocks else "No external context retrieved."

    history = list(state.get("messages") or [])
    if len(history) > settings.max_history_messages:
        history = history[-settings.max_history_messages :]

    system_msg = SystemMessage(
        content=f"{GENERATOR_SYSTEM_PROMPT}\n\n### Context\n{context_text}"
    )
    response = await _chat_llm().ainvoke([system_msg, *history])
    raw_content = response.content if isinstance(response.content, str) else str(response.content)
    cleaned = strip_think_tags(raw_content)

    return {
        "messages": [AIMessage(content=cleaned)],
        "timings_ms": _record_timing(state, "generate", t0),
    }
