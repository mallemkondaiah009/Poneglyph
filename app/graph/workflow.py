from typing import Optional
import aiosqlite
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph
from app.config import get_settings
from app.graph.nodes import (
    generate_node,
    grade_documents_node,
    retrieve_node,
    rewrite_query_node,
    router_node,
    sql_query_node,
    web_search_node,
)
from app.graph.state import AgentState


def _route_after_router(state: AgentState) -> str:
    route = state.get("route", "direct")
    if route == "sql_query":
        return "sql_query"
    if route == "vectorstore":
        return "retrieve"
    if route == "web_search":
        return "web_search"
    return "generate"


def _route_after_sql(state: AgentState) -> str:
    if state.get("has_relevant_docs"):
        return "generate"
    return "retrieve"


def _route_after_grade(state: AgentState) -> str:
    settings = get_settings()
    if state.get("has_relevant_docs"):
        return "generate"
    if state.get("rewrite_count", 0) < settings.max_rewrite_attempts:
        return "rewrite_query"
    return "web_search"


class GraphManager:
    """Manages the compiled LangGraph workflow and its AsyncSqliteSaver connection."""

    def __init__(self) -> None:
        self._conn: Optional[aiosqlite.Connection] = None
        self.graph = None

    async def startup(self) -> None:
        settings = get_settings()
        self._conn = await aiosqlite.connect(str(settings.checkpoints_db))
        checkpointer = AsyncSqliteSaver(self._conn)
        await checkpointer.setup()
        await self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS thread_meta (
                thread_id TEXT PRIMARY KEY,
                title TEXT,
                pinned INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        await self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS message_traces (
                thread_id TEXT NOT NULL,
                msg_index INTEGER NOT NULL,
                steps_json TEXT NOT NULL,
                duration_ms REAL NOT NULL DEFAULT 0,
                route TEXT,
                citations_json TEXT,
                PRIMARY KEY (thread_id, msg_index)
            )
            """
        )
        await self._conn.commit()

        builder = StateGraph(AgentState)
        builder.add_node("router", router_node)
        builder.add_node("sql_query", sql_query_node)
        builder.add_node("retrieve", retrieve_node)
        builder.add_node("grade_documents", grade_documents_node)
        builder.add_node("rewrite_query", rewrite_query_node)
        builder.add_node("web_search", web_search_node)
        builder.add_node("generate", generate_node)

        builder.add_edge(START, "router")
        builder.add_conditional_edges(
            "router",
            _route_after_router,
            {
                "sql_query": "sql_query",
                "retrieve": "retrieve",
                "web_search": "web_search",
                "generate": "generate",
            },
        )
        builder.add_conditional_edges(
            "sql_query",
            _route_after_sql,
            {
                "generate": "generate",
                "retrieve": "retrieve",
            },
        )
        builder.add_edge("retrieve", "grade_documents")
        builder.add_conditional_edges(
            "grade_documents",
            _route_after_grade,
            {
                "generate": "generate",
                "rewrite_query": "rewrite_query",
                "web_search": "web_search",
            },
        )
        builder.add_edge("rewrite_query", "retrieve")
        builder.add_edge("web_search", "generate")
        builder.add_edge("generate", END)

        self.graph = builder.compile(checkpointer=checkpointer)

    async def list_threads(self) -> list[dict]:
        """List all persisted conversation threads from SQLite checkpointer."""
        if self._conn is None or self.graph is None:
            return []
        from langchain_core.messages import HumanMessage

        cursor = await self._conn.execute(
            "SELECT thread_id FROM checkpoints GROUP BY thread_id ORDER BY MAX(checkpoint_id) DESC"
        )
        rows = await cursor.fetchall()
        await cursor.close()

        meta_cur = await self._conn.execute("SELECT thread_id, title, pinned FROM thread_meta")
        meta_rows = await meta_cur.fetchall()
        await meta_cur.close()
        meta_map = {tid: {"title": t, "pinned": bool(p)} for tid, t, p in meta_rows}

        threads: list[dict] = []
        for (thread_id,) in rows:
            override = meta_map.get(thread_id, {})
            custom_title = override.get("title")
            is_pinned = bool(override.get("pinned", False))
            try:
                snap = await self.graph.aget_state({"configurable": {"thread_id": thread_id}})
                msgs = (snap.values or {}).get("messages", []) if snap else []
                first_user = next(
                    (
                        (m.content if isinstance(m.content, str) else str(m.content)).strip()
                        for m in msgs
                        if isinstance(m, HumanMessage)
                    ),
                    "",
                )
                default_title = (first_user[:48] + "…") if len(first_user) > 48 else (first_user or thread_id)
                threads.append(
                    {
                        "thread_id": thread_id,
                        "title": custom_title or default_title,
                        "message_count": len(msgs),
                        "pinned": is_pinned,
                    }
                )
            except Exception:
                threads.append(
                    {
                        "thread_id": thread_id,
                        "title": custom_title or thread_id,
                        "message_count": 0,
                        "pinned": is_pinned,
                    }
                )
        # Pinned chats always come first
        threads.sort(key=lambda t: (0 if t["pinned"] else 1))
        return threads

    async def update_thread_meta(
        self,
        thread_id: str,
        title: Optional[str] = None,
        pinned: Optional[bool] = None,
    ) -> dict:
        """Persist custom title and/or pinned state for a conversation thread."""
        if self._conn is None:
            return {"thread_id": thread_id, "title": title, "pinned": bool(pinned)}
        cur = await self._conn.execute(
            "SELECT title, pinned FROM thread_meta WHERE thread_id = ?",
            (thread_id,),
        )
        row = await cur.fetchone()
        await cur.close()
        new_title = title.strip() if title is not None else (row[0] if row else None)
        new_pinned = int(pinned) if pinned is not None else (int(row[1]) if row else 0)
        await self._conn.execute(
            """
            INSERT INTO thread_meta (thread_id, title, pinned)
            VALUES (?, ?, ?)
            ON CONFLICT(thread_id) DO UPDATE SET
                title = excluded.title,
                pinned = excluded.pinned
            """,
            (thread_id, new_title, new_pinned),
        )
        await self._conn.commit()
        return {"thread_id": thread_id, "title": new_title, "pinned": bool(new_pinned)}

    async def save_message_trace(
        self,
        thread_id: str,
        msg_index: int,
        steps: list[dict],
        duration_ms: float,
        route: str,
        citations: list[dict],
    ) -> None:
        """Persist reasoning trace steps and citations for an assistant message."""
        if self._conn is None:
            return
        import json

        await self._conn.execute(
            """
            INSERT INTO message_traces (thread_id, msg_index, steps_json, duration_ms, route, citations_json)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(thread_id, msg_index) DO UPDATE SET
                steps_json = excluded.steps_json,
                duration_ms = excluded.duration_ms,
                route = excluded.route,
                citations_json = excluded.citations_json
            """,
            (
                thread_id,
                msg_index,
                json.dumps(steps),
                float(duration_ms),
                route,
                json.dumps(citations),
            ),
        )
        await self._conn.commit()

    async def get_thread_traces(self, thread_id: str) -> dict[int, dict]:
        """Load persisted trace metadata indexed by 0-based assistant message index."""
        if self._conn is None:
            return {}
        import json

        cur = await self._conn.execute(
            """
            SELECT msg_index, steps_json, duration_ms, route, citations_json
            FROM message_traces
            WHERE thread_id = ?
            ORDER BY msg_index ASC
            """,
            (thread_id,),
        )
        rows = await cur.fetchall()
        await cur.close()
        result: dict[int, dict] = {}
        for msg_index, steps_json, duration_ms, route, citations_json in rows:
            try:
                steps = json.loads(steps_json) if steps_json else []
            except Exception:
                steps = []
            try:
                citations = json.loads(citations_json) if citations_json else []
            except Exception:
                citations = []
            result[int(msg_index)] = {
                "trace_steps": steps,
                "duration_ms": float(duration_ms or 0),
                "route": route or "",
                "citations": citations,
            }
        return result

    async def delete_thread(self, thread_id: str) -> bool:
        """Delete a persisted thread from SQLite checkpoints and metadata."""
        if self._conn is None:
            return False
        cur = await self._conn.execute("DELETE FROM checkpoints WHERE thread_id = ?", (thread_id,))
        deleted = cur.rowcount > 0
        await cur.close()
        for sql in (
            "DELETE FROM writes WHERE thread_id = ?",
            "DELETE FROM thread_meta WHERE thread_id = ?",
            "DELETE FROM message_traces WHERE thread_id = ?",
        ):
            try:
                await self._conn.execute(sql, (thread_id,))
            except Exception:
                pass
        await self._conn.commit()
        return deleted

    async def shutdown(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None


graph_manager = GraphManager()
