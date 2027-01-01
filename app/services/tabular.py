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


def _strip_sql_literals(sql: str) -> str:
    """Remove single-quoted strings and double-quoted identifiers before keyword safety checks."""
    s = re.sub(r"'(?:''|[^'])*'", "''", sql)
    s = re.sub(r'"(?:""|[^"])*"', '""', s)
    return s


def _format_exact_val(v: Any) -> str:
    if pd.isna(v):
        return ""
    if isinstance(v, float):
        if v.is_integer():
            return str(int(v))
        # round(v, 8) cleans IEEE-754 sum noise (660664.8199999999 -> 660664.82) while keeping exact decimals
        return str(round(v, 8))
    return str(v)


def _detect_header_row(df_raw: pd.DataFrame) -> int:
    """Detect the real header row in Excel/CSV sheets that have banner/title rows above the table."""
    if df_raw.empty:
        return 0
    best_idx = 0
    best_score = -1
    limit = min(10, len(df_raw))
    for i in range(limit):
        row = df_raw.iloc[i]
        non_null = row.dropna()
        if len(non_null) == 0:
            continue
        str_count = sum(1 for v in non_null if isinstance(v, str) and v.strip())
        # Real header row has many distinct non-empty text labels
        score = len(non_null) * 2 + str_count
        if score > best_score:
            best_score = score
            best_idx = i
    # Only shift away from row 0 if row 0 is noticeably sparser (e.g. title banner row)
    r0_non_null = int(df_raw.iloc[0].dropna().shape[0])
    best_non_null = int(df_raw.iloc[best_idx].dropna().shape[0])
    if best_idx > 0 and best_non_null >= max(r0_non_null * 2, r0_non_null + 2):
        return best_idx
    return 0


def _load_clean_frame(raw_df: pd.DataFrame) -> pd.DataFrame:
    """Apply header detection and strip whitespace from string columns while preserving exact values."""
    if raw_df.empty:
        return raw_df
    hdr = _detect_header_row(raw_df)
    headers = [
        str(h).strip() if pd.notna(h) and str(h).strip() else f"col_{idx}"
        for idx, h in enumerate(raw_df.iloc[hdr].tolist(), start=1)
    ]
    df = raw_df.iloc[hdr + 1 :].copy()
    df.columns = headers
    # Attempt numeric conversion per column only when all non-empty values parse cleanly
    for col in df.columns:
        if df[col].dtype == object:
            stripped = df[col].map(lambda v: v.strip() if isinstance(v, str) else v)
            non_empty = stripped.dropna()
            non_empty = non_empty[non_empty != ""]
            if not non_empty.empty:
                coerced = pd.to_numeric(non_empty, errors="coerce")
                if coerced.notna().all():
                    df[col] = pd.to_numeric(stripped.replace("", pd.NA), errors="coerce")
                    continue
            df[col] = stripped.replace("", pd.NA)
    return df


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
        self._col_embed_cache: dict[tuple[str, int], tuple[list[str], list[list[float]]]] = {}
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
                raw = pd.read_csv(file_path, header=None, dtype=object)
                frames.append((Path(source_name).stem, _load_clean_frame(raw)))
            elif ext == ".xlsx":
                sheets = pd.read_excel(file_path, sheet_name=None, header=None, dtype=object)
                for sheet_name, raw in sheets.items():
                    frames.append((str(sheet_name), _load_clean_frame(raw)))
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
                    # Drop completely empty rows ONLY — preserve ALL columns in exact original Excel order
                    # (so column counts, first/last column names, and empty headers like "VEND DESIGN" stay exact)
                    df = df.dropna(how="all")
                    if df.empty and len(df.columns) == 0:
                        continue

                    # Deduplicate sanitized column names and preserve original headers for LLM grounding
                    new_cols: list[str] = []
                    orig_cols: list[str] = []
                    seen: dict[str, int] = {}
                    for c_i, raw_col in enumerate(df.columns, start=1):
                        raw_str = str(raw_col).strip()
                        base = _safe_ident(raw_str, fallback=f"col_{c_i}")
                        if base in seen:
                            seen[base] += 1
                            base = f"{base}_{seen[base]}"
                        else:
                            seen[base] = 0
                        new_cols.append(base)
                        orig_cols.append(raw_str)
                    df.columns = new_cols

                    table_name = _safe_ident(f"doc_{doc_id}_{sheet_name}_{idx}", fallback=f"tbl_{doc_id}_{idx}")
                    conn.register("_tmp_df", df)
                    conn.execute(f'CREATE OR REPLACE TABLE "{table_name}" AS SELECT * FROM _tmp_df')
                    conn.unregister("_tmp_df")

                    row_count = int(len(df))
                    cols_meta = [
                        {"name": col, "orig_name": orig, "dtype": str(df[col].dtype)}
                        for col, orig in zip(df.columns, orig_cols)
                    ]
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

    def _semantic_rank_columns(
        self,
        table_name: str,
        col_descriptors: list[tuple[int, str, str, str, bool]],
        query: str,
        top_k: int = 12,
    ) -> list[str]:
        """Rank columns semantically using the already-loaded local embedding model (hybrid schema linking)."""
        if not query or not col_descriptors:
            return []
        try:
            import math
            from app.services.embeddings import get_embeddings

            emb = get_embeddings()
            cache_key = (table_name, len(col_descriptors))
            cached = self._col_embed_cache.get(cache_key)
            if cached is None:
                texts = [d[3] for d in col_descriptors]
                vecs = emb.embed_documents(texts)
                cached = (texts, vecs)
                self._col_embed_cache[cache_key] = cached
            _, col_vecs = cached

            q_vec = emb.embed_query(query)
            q_norm = math.sqrt(sum(x * x for x in q_vec)) or 1.0

            scored: list[tuple[float, tuple[int, str, str, str, bool]]] = []
            for desc, c_vec in zip(col_descriptors, col_vecs):
                c_norm = math.sqrt(sum(x * x for x in c_vec)) or 1.0
                sim = sum(a * b for a, b in zip(q_vec, c_vec)) / (q_norm * c_norm)
                scored.append((sim, desc))

            scored.sort(key=lambda item: item[0], reverse=True)
            lines: list[str] = []
            for sim, (col_pos, cname, orig, _, is_empty) in scored[:top_k]:
                if sim < 0.30:
                    continue
                status = " [EMPTY/NULL]" if is_empty else ""
                lines.append(f'#{col_pos} "{cname}" (Excel header: {orig}){status}')
            return lines
        except Exception as exc:
            logger.debug("Semantic schema linking skipped (%s)", exc)
            return []

    def delete_doc_tables(self, doc_id: str) -> int:
        tables = self.list_tables([doc_id])
        if not tables:
            return 0
        with self._lock:
            conn = self._connect()
            try:
                for t in tables:
                    conn.execute(f'DROP TABLE IF EXISTS "{t["table_name"]}"')
                    for k in [ck for ck in self._col_embed_cache if ck[0] == t["table_name"]]:
                        self._col_embed_cache.pop(k, None)
                conn.execute("DELETE FROM table_registry WHERE doc_id = ?", (doc_id,))
            finally:
                conn.close()
        return len(tables)

    def get_schema_summary(self, doc_ids: Optional[list[str]] = None, query: str = "") -> str:
        """Build a compact vertical schema + non-null sample values + query-matched columns (handles 200+ col sheets)."""
        tables = self.list_tables(doc_ids)
        if not tables:
            return ""
        _q_stop = {
            "what", "value", "values", "give", "show", "tell", "the", "and", "for", "from",
            "column", "columns", "col", "name", "names", "total", "sum", "avg", "average",
            "count", "sheet", "excel", "csv", "data", "row", "rows", "file", "find", "list",
            "are", "with", "this", "that", "how", "many", "much", "all", "last", "first",
        }
        q_tokens = {tok for tok in re.findall(r"[a-z0-9]{3,}", (query or "").lower()) if tok not in _q_stop}
        parts: list[str] = []
        with self._lock:
            conn = self._connect()
            try:
                for t in tables:
                    tname = t["table_name"]
                    try:
                        sample_df = conn.execute(f'SELECT * FROM "{tname}" LIMIT 50').df()
                    except Exception:
                        sample_df = pd.DataFrame()

                    col_lines: list[str] = []
                    empty_col_labels: list[str] = []
                    query_matched_empty: list[str] = []
                    col_descriptors: list[tuple[int, str, str, str, bool]] = []
                    all_cols = t["columns"]
                    for col_pos, c in enumerate(all_cols, start=1):
                        cname = c["name"]
                        orig = c.get("orig_name") or cname
                        dtype = c.get("dtype", "unknown")
                        samples: list[str] = []
                        is_empty = False
                        if not sample_df.empty and cname in sample_df.columns:
                            non_null = sample_df[cname].dropna()
                            if non_null.empty:
                                is_empty = True
                                lbl_e = orig if orig.lower() == cname else f"{cname} ({orig})"
                                empty_col_labels.append(lbl_e)
                                low_c = f"{cname} {orig}".lower()
                                if q_tokens and any(tok in low_c for tok in q_tokens):
                                    query_matched_empty.append(f'#{col_pos} "{cname}" (Excel header: {orig})')
                                readable_orig = re.sub(r"[_]+", " ", orig)
                                col_descriptors.append((col_pos, cname, orig, f"{orig} {readable_orig} column (empty)", True))
                                continue
                            seen_s: set[str] = set()
                            for val in non_null:
                                s = _format_exact_val(val).replace("\n", " ")[:48]
                                if s and s not in seen_s:
                                    seen_s.add(s)
                                    samples.append(s)
                                if len(samples) >= 3:
                                    break
                        readable_orig = re.sub(r"[_]+", " ", orig)
                        ex_str = f" examples: {', '.join(samples)}" if samples else ""
                        col_descriptors.append((col_pos, cname, orig, f"{orig} {readable_orig} [{dtype}]{ex_str}", False))
                        label = f'"{cname}"' if orig.lower() == cname else f'"{cname}" (Excel header: {orig})'
                        sample_hint = f" — examples: {', '.join(samples)}" if samples else ""
                        col_lines.append(f"  - #{col_pos} {label} [{dtype}]{sample_hint}")

                    semantic_hits = self._semantic_rank_columns(tname, col_descriptors, query, top_k=12)
                    semantic_note = ""
                    if semantic_hits:
                        semantic_note = (
                            "Most relevant columns for this question (semantic schema link): "
                            + ", ".join(semantic_hits)
                            + "\n"
                        )

                    first_col = all_cols[0] if all_cols else None
                    last_col = all_cols[-1] if all_cols else None
                    order_info = ""
                    if first_col and last_col:
                        f_lbl = first_col.get("orig_name") or first_col["name"]
                        l_lbl = last_col.get("orig_name") or last_col["name"]
                        order_info = (
                            f"Total columns: {len(all_cols)} | "
                            f'First column (#1): "{first_col["name"]}" (Excel header: {f_lbl}) | '
                            f'Last column (#{len(all_cols)}): "{last_col["name"]}" (Excel header: {l_lbl})\n'
                        )

                    empty_note = ""
                    if query_matched_empty:
                        empty_note += (
                            f"\nMatched EMPTY (all-NULL/blank) columns for your question: "
                            + ", ".join(query_matched_empty[:20])
                        )
                    if empty_col_labels:
                        shown_empty = ", ".join(empty_col_labels[:40])
                        tail_empty = f" ... (+{len(empty_col_labels) - 40} more)" if len(empty_col_labels) > 40 else ""
                        empty_note += (
                            f"\nEmpty (all-NULL / blank) columns ({len(empty_col_labels)}): "
                            f"{shown_empty}{tail_empty}"
                        )
                        if last_col and len(empty_col_labels) > 40:
                            last_name = last_col.get("orig_name") or last_col["name"]
                            if last_name not in shown_empty:
                                empty_note += f" [Last empty col: {last_col['name']} ({last_name})]"

                    if len(col_lines) > 120:
                        col_lines = col_lines[:120] + [f"  ... (+{len(col_lines) - 120} more columns)"]

                    parts.append(
                        f'Table "{tname}" (file: {t["source"]}, sheet: {t["sheet_name"]}, rows: {t["row_count"]})\n'
                        f"{order_info}"
                        f"{semantic_note}"
                        f"Populated columns:\n" + "\n".join(col_lines) + empty_note
                    )
            finally:
                conn.close()
        return "\n\n".join(parts)

    def run_sql_query(self, sql: str, max_rows: int = 200) -> dict[str, Any]:
        """Safely execute a read-only SELECT/WITH/DESCRIBE query in DuckDB."""
        cleaned = sql.strip().rstrip(";").strip()
        if not cleaned:
            raise ValueError("Empty SQL query.")
        # Check stripped SQL so column names/values like 'updated_at' or 'COPY' never false-positive
        stripped = _strip_sql_literals(cleaned)
        if _FORBIDDEN_SQL_RE.search(stripped):
            raise ValueError("Only read-only SQL queries (SELECT / WITH / DESCRIBE) are allowed.")
        if not re.match(r"^(SELECT|WITH|DESCRIBE|SUMMARIZE)\b", stripped, re.IGNORECASE):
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
        exact_text = ""
        if not df.empty:
            exact_df = df.copy()
            for col in exact_df.columns:
                exact_df[col] = exact_df[col].map(_format_exact_val)
            md = exact_df.to_markdown(index=False, disable_numparse=True)
            if len(exact_df) == 1:
                row0 = exact_df.iloc[0]
                pairs = [f"{col} = {row0[col] if row0[col] != '' else '(EMPTY / NULL)'}" for col in exact_df.columns]
                exact_text = "Exact SQL result (1 row):\n" + "\n".join(f"- {p}" for p in pairs)
        else:
            md = "(No rows returned)"
            exact_text = "(No rows returned)"
        return {
            "sql": cleaned,
            "row_count": int(len(df)),
            "truncated": truncated,
            "markdown": md,
            "exact_text": exact_text,
        }

    def try_exact_metadata_answer(self, query: str, doc_ids: Optional[list[str]] = None) -> Optional[dict[str, Any]]:
        """Deterministically answer column-position/count/row-count questions with 100% accuracy (no LLM SQL guessing)."""
        tables = self.list_tables(doc_ids)
        if not tables:
            return None
        q = (query or "").strip().lower()
        if not q:
            return None

        t = tables[0]
        all_cols = t["columns"]
        n_cols = len(all_cols)
        n_rows = t["row_count"]
        source_label = f"{t['source']} ({t['sheet_name']})"

        def _col_label(idx_1based: int) -> str:
            c = all_cols[idx_1based - 1]
            orig = c.get("orig_name") or c["name"]
            return orig

        def _result(desc: str, value: str) -> dict[str, Any]:
            return {
                "doc_id": t["doc_id"],
                "source": source_label,
                "content": f"Source: {source_label}\nExact spreadsheet metadata lookup:\n- {desc} = {value}",
            }

        is_col_q = any(w in q for w in ("column", "colom", "col ", "cols", "header", "field")) or q.endswith(" col")
        is_row_q = any(w in q for w in ("row", "rows", "record", "records", "entry", "entries"))

        # 1) "how many columns" / "total columns"
        if is_col_q and any(w in q for w in ("how many", "total", "count", "number of")) and "empty" not in q and "blank" not in q:
            return _result("total_columns", str(n_cols))

        # 2) "how many rows" / "total rows"
        if is_row_q and any(w in q for w in ("how many", "total", "count", "number of")):
            return _result("total_rows", str(n_rows))

        # 3) "first column"
        if is_col_q and ("first" in q or "1st" in q) and n_cols >= 1:
            return _result(f"column_#1 (first column of {n_cols})", _col_label(1))

        # 4) "last column"
        if is_col_q and "last" in q and n_cols >= 1:
            return _result(f"column_#{n_cols} (last column of {n_cols})", _col_label(n_cols))

        # 5) Nth column (e.g. "209 colom name", "column 209", "209th column", "col 13")
        if is_col_q and not any(w in q for w in ("sum", "total", "avg", "average", "max", "min")):
            m = re.search(r"\b(\d{1,4})(?:st|nd|rd|th)?\b", q)
            if m:
                pos = int(m.group(1))
                if 1 <= pos <= n_cols:
                    return _result(f"column_#{pos} (of {n_cols})", _col_label(pos))
                return _result(f"column_#{pos}", f"Out of range — sheet only has {n_cols} columns (1 to {n_cols})")

        # 6) "how many empty columns"
        if is_col_q and any(w in q for w in ("empty", "blank", "null")) and any(w in q for w in ("how many", "count", "total", "number of")):
            with self._lock:
                conn = self._connect()
                try:
                    df = conn.execute(f'SELECT * FROM "{t["table_name"]}"').df()
                finally:
                    conn.close()
            empty_count = sum(1 for c in all_cols if c["name"] in df.columns and df[c["name"]].dropna().empty)
            populated_count = n_cols - empty_count
            return _result("empty_columns", f"{empty_count} empty columns (and {populated_count} populated columns out of {n_cols} total)")

        return None


_tabular_store: Optional[TabularStore] = None
_tabular_lock = threading.Lock()


def get_tabular_store() -> TabularStore:
    global _tabular_store
    if _tabular_store is None:
        with _tabular_lock:
            if _tabular_store is None:
                _tabular_store = TabularStore()
    return _tabular_store
