import json
import logging
import re
import threading
from pathlib import Path
from typing import Any, Optional
import pandas as pd
from app.config import get_settings

logger = logging.getLogger(__name__)

_FORBIDDEN_SQL_RE = re.compile(
    r"\b(DROP|DELETE|UPDATE|INSERT|ALTER|CREATE|TRUNCATE|REPLACE|ATTACH|DETACH|COPY|EXPORT|IMPORT|PRAGMA)\b",
    re.IGNORECASE,
)


def _safe_ident(name: str, fallback: str = "col") -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_]+", "_", str(name).strip().lower()).strip("_")
    if not cleaned:
        cleaned = fallback
    if cleaned[0].isdigit():
        cleaned = f"t_{cleaned}"
    return cleaned[:60]


class TabularStore:
    """Persistent DuckDB store enabling exact SQL analytics over uploaded CSV and Excel files."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._db_path = get_settings().data_dir / "tables.duckdb"
        self._ensure_registry()

    def _connect(self):
        import duckdb

        return duckdb.connect(str(self._db_path))

    def _ensure_registry(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS table_registry (
                        table_name VARCHAR PRIMARY KEY,
                        doc_id VARCHAR,
                        source VARCHAR,
                        sheet_name VARCHAR,
                        row_count INTEGER,
                        columns_json VARCHAR
                    )
                    """
                )
            finally:
                conn.close()

    def register_file_tables(self, doc_id: str, file_path: Path, source_name: str) -> list[dict[str, Any]]:
        """Load every sheet of an .xlsx or a .csv file into DuckDB tables."""
        ext = file_path.suffix.lower()
        if ext not in (".csv", ".xlsx"):
            return []

        frames: list[tuple[str, pd.DataFrame]] = []
        try:
            if ext == ".csv":
                df = pd.read_csv(file_path)
                frames.append((Path(source_name).stem, df))
            elif ext == ".xlsx":
                sheets = pd.read_excel(file_path, sheet_name=None)
                for sheet_name, df in sheets.items():
                    frames.append((str(sheet_name), df))
        except Exception as exc:
            logger.warning("Failed to load %s into pandas for DuckDB: %s", source_name, exc)
            return []

        registered: list[dict[str, Any]] = []
        with self._lock:
            conn = self._connect()
            try:
                for idx, (sheet_name, df) in enumerate(frames, start=1):
                    if df.empty and len(df.columns) == 0:
                        continue
                    # Drop completely empty rows/cols
                    df = df.dropna(how="all").dropna(axis=1, how="all")
                    if df.empty:
                        continue

                    # Deduplicate sanitized column names
                    new_cols: list[str] = []
                    seen: dict[str, int] = {}
                    for c_i, raw_col in enumerate(df.columns, start=1):
                        base = _safe_ident(str(raw_col), fallback=f"col_{c_i}")
                        if base in seen:
                            seen[base] += 1
                            base = f"{base}_{seen[base]}"
                        else:
                            seen[base] = 0
                        new_cols.append(base)
                    df.columns = new_cols

                    table_name = _safe_ident(f"doc_{doc_id}_{sheet_name}_{idx}", fallback=f"tbl_{doc_id}_{idx}")
                    conn.register("_tmp_df", df)
                    conn.execute(f'CREATE OR REPLACE TABLE "{table_name}" AS SELECT * FROM _tmp_df')
                    conn.unregister("_tmp_df")

                    row_count = int(len(df))
                    cols_meta = [{"name": col, "dtype": str(df[col].dtype)} for col in df.columns]
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO table_registry
                        (table_name, doc_id, source, sheet_name, row_count, columns_json)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (table_name, doc_id, source_name, sheet_name, row_count, json.dumps(cols_meta)),
                    )
                    registered.append(
                        {
                            "table_name": table_name,
                            "doc_id": doc_id,
                            "source": source_name,
                            "sheet_name": sheet_name,
                            "row_count": row_count,
                            "columns": cols_meta,
                        }
                    )
            finally:
                conn.close()
        return registered

    def sync_existing_files(self) -> int:
        """Backfill any existing .csv / .xlsx files in data/files/ that aren't registered yet."""
        settings = get_settings()
        existing_docs = {t["doc_id"] for t in self.list_tables()}
        added = 0
        for f in settings.files_dir.iterdir():
            if f.suffix.lower() not in (".csv", ".xlsx") or "_" not in f.name:
                continue
            doc_id, original_name = f.name.split("_", 1)
            if doc_id in existing_docs:
                continue
            res = self.register_file_tables(doc_id, f, original_name)
            added += len(res)
        return added

    def list_tables(self, doc_ids: Optional[list[str]] = None) -> list[dict[str, Any]]:
        with self._lock:
            conn = self._connect()
            try:
                if doc_ids:
                    placeholders = ",".join(["?"] * len(doc_ids))
                    rows = conn.execute(
                        f"SELECT table_name, doc_id, source, sheet_name, row_count, columns_json "
                        f"FROM table_registry WHERE doc_id IN ({placeholders})",
                        doc_ids,
                    ).fetchall()
                else:
                    rows = conn.execute(
                        "SELECT table_name, doc_id, source, sheet_name, row_count, columns_json FROM table_registry"
                    ).fetchall()
            finally:
                conn.close()

        return [
            {
                "table_name": r[0],
                "doc_id": r[1],
                "source": r[2],
                "sheet_name": r[3],
                "row_count": r[4],
                "columns": json.loads(r[5] or "[]"),
            }
            for r in rows
        ]

    def delete_doc_tables(self, doc_id: str) -> int:
        tables = self.list_tables([doc_id])
        if not tables:
            return 0
        with self._lock:
            conn = self._connect()
            try:
                for t in tables:
                    conn.execute(f'DROP TABLE IF EXISTS "{t["table_name"]}"')
                conn.execute("DELETE FROM table_registry WHERE doc_id = ?", (doc_id,))
            finally:
                conn.close()
        return len(tables)

    def get_schema_summary(self, doc_ids: Optional[list[str]] = None) -> str:
        """Build a concise schema + sample-row summary for SQL generation."""
        tables = self.list_tables(doc_ids)
        if not tables:
            return ""
        parts: list[str] = []
        with self._lock:
            conn = self._connect()
            try:
                for t in tables:
                    cols = ", ".join(f'{c["name"]} ({c["dtype"]})' for c in t["columns"])
                    try:
                        sample_df = conn.execute(f'SELECT * FROM "{t["table_name"]}" LIMIT 3').df()
                        sample_str = sample_df.to_markdown(index=False)
                    except Exception:
                        sample_str = ""
                    parts.append(
                        f'Table "{t["table_name"]}" (file: {t["source"]}, sheet: {t["sheet_name"]}, rows: {t["row_count"]})\n'
                        f"Columns: {cols}\n"
                        f"{sample_str}"
                    )
            finally:
                conn.close()
        return "\n\n".join(parts)

    def run_sql_query(self, sql: str, max_rows: int = 200) -> dict[str, Any]:
        """Safely execute a read-only SELECT/WITH/DESCRIBE query in DuckDB."""
        cleaned = sql.strip().rstrip(";").strip()
        if not cleaned:
            raise ValueError("Empty SQL query.")
        if _FORBIDDEN_SQL_RE.search(cleaned):
            raise ValueError("Only read-only SQL queries (SELECT / WITH / DESCRIBE) are allowed.")
        if not re.match(r"^(SELECT|WITH|DESCRIBE|SUMMARIZE)\b", cleaned, re.IGNORECASE):
            raise ValueError("Query must start with SELECT, WITH, DESCRIBE, or SUMMARIZE.")

        with self._lock:
            conn = self._connect()
            try:
                df = conn.execute(cleaned).df()
            finally:
                conn.close()

        truncated = len(df) > max_rows
        if truncated:
            df = df.head(max_rows)
        # Convert to exact strings before Markdown rendering so tabulate never rounds decimals
        if not df.empty:
            exact_df = df.copy()
            for col in exact_df.columns:
                exact_df[col] = exact_df[col].map(
                    lambda v: "" if pd.isna(v) else (str(v) if not isinstance(v, float) else (str(int(v)) if v.is_integer() else str(v)))
                )
            md = exact_df.to_markdown(index=False, disable_numparse=True)
        else:
            md = "(No rows returned)"
        return {
            "sql": cleaned,
            "row_count": int(len(df)),
            "truncated": truncated,
            "markdown": md,
        }


_tabular_store: Optional[TabularStore] = None
_tabular_lock = threading.Lock()


def get_tabular_store() -> TabularStore:
    global _tabular_store
    if _tabular_store is None:
        with _tabular_lock:
            if _tabular_store is None:
                _tabular_store = TabularStore()
    return _tabular_store
