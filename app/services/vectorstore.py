import json
import logging
import re
import shutil
import sqlite3
import threading
from pathlib import Path
from typing import Any, Optional
import bm25s
from langchain_chroma import Chroma
from langchain_core.documents import Document
from app.config import get_settings
from app.models.schemas import DocumentInfo
from app.services.embeddings import get_embeddings

logger = logging.getLogger(__name__)

_TABLE_QUERY_RE = re.compile(r"\btable\s*\d*\b", re.IGNORECASE)
_FIGURE_QUERY_RE = re.compile(r"\b(figure|fig|chart|diagram|image)\.?\s*\d*\b", re.IGNORECASE)


class HybridVectorStore:
    """Persistent ChromaDB vector store + bm25s sparse keyword index with weighted RRF."""

    def __init__(self) -> None:
        settings = get_settings()
        self._embeddings = get_embeddings()
        self._chroma = Chroma(
            collection_name=settings.chroma_collection,
            embedding_function=self._embeddings,
            persist_directory=str(settings.chroma_dir),
            collection_metadata={"hnsw:space": "cosine"},
        )
        self._lock = threading.Lock()
        self._bm25_dir: Path = settings.bm25_dir
        self._docs_db_path: Path = settings.data_dir / "documents.db"
        self._docs_conn = sqlite3.connect(str(self._docs_db_path), check_same_thread=False)
        self._docs_conn.execute("PRAGMA journal_mode=WAL;")
        self._docs_conn.execute(
            """
            CREATE TABLE IF NOT EXISTS documents_summary (
                doc_id TEXT PRIMARY KEY,
                source TEXT NOT NULL,
                source_type TEXT NOT NULL,
                file_hash TEXT NOT NULL DEFAULT '',
                chunk_count INTEGER NOT NULL DEFAULT 0,
                text_chunks INTEGER NOT NULL DEFAULT 0,
                table_chunks INTEGER NOT NULL DEFAULT 0,
                image_chunks INTEGER NOT NULL DEFAULT 0,
                preview_url TEXT,
                created_at TEXT NOT NULL DEFAULT ''
            )
            """
        )
        self._docs_conn.commit()
        self._bm25_retriever: Optional[bm25s.BM25] = None
        self._bm25_docs: list[Document] = []
        if not self._load_bm25_from_disk():
            self.rebuild_bm25()

    def _chroma_count(self) -> int:
        try:
            return int(self._chroma._collection.count())
        except Exception:
            raw = self._chroma.get(include=[])
            return len(raw.get("ids") or [])

    def _clear_bm25_disk(self) -> None:
        if self._bm25_dir.exists():
            shutil.rmtree(self._bm25_dir, ignore_errors=True)
        self._bm25_dir.mkdir(parents=True, exist_ok=True)

    def _load_bm25_from_disk(self) -> bool:
        """Load persisted bm25s index if present and in sync with ChromaDB."""
        docs_path = self._bm25_dir / "docs.json"
        if not docs_path.exists():
            return False
        try:
            with self._lock:
                chroma_count = self._chroma_count()
                payload = json.loads(docs_path.read_text(encoding="utf-8"))
                if len(payload) != chroma_count:
                    logger.info(
                        "Persisted bm25s index out of sync (disk=%d, chroma=%d); rebuilding.",
                        len(payload),
                        chroma_count,
                    )
                    return False
                docs = [
                    Document(page_content=item["page_content"], metadata=item.get("metadata") or {})
                    for item in payload
                ]
                self._bm25_docs = docs
                if docs:
                    self._bm25_retriever = bm25s.BM25.load(str(self._bm25_dir), mmap=False)
                else:
                    self._bm25_retriever = None
                logger.info("Loaded persistent bm25s index from disk (%d chunks).", len(docs))
                return True
        except Exception as exc:
            logger.warning("Failed to load persisted bm25s index (%s); rebuilding.", exc)
            return False

    def _save_bm25_to_disk(self, retriever: Optional[bm25s.BM25], docs: list[Document]) -> None:
        """Persist bm25s index and paired Document metadata to data/bm25_index/."""
        try:
            self._clear_bm25_disk()
            if retriever is not None and docs:
                retriever.save(str(self._bm25_dir))
            payload = [
                {"page_content": d.page_content, "metadata": d.metadata}
                for d in docs
            ]
            (self._bm25_dir / "docs.json").write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning("Failed to persist bm25s index to disk: %s", exc)

    def rebuild_bm25(self) -> None:
        """Rebuild the bm25s index from all chunks stored in ChromaDB and persist to disk."""
        with self._lock:
            raw = self._chroma.get(include=["documents", "metadatas"])
            ids = raw.get("ids") or []
            texts = raw.get("documents") or []
            metadatas = raw.get("metadatas") or []

            docs: list[Document] = []
            corpus: list[str] = []

            for cid, text, meta in zip(ids, texts, metadatas):
                if not text:
                    continue
                m = dict(meta or {})
                m["chunk_id"] = cid
                docs.append(Document(page_content=text, metadata=m))
                # Index raw content + optional AI summary metadata if present
                summary = m.get("ai_summary", "")
                corpus.append(f"{summary}\n{text}" if summary else text)

            self._bm25_docs = docs

            if corpus:
                tokenized = bm25s.tokenize(corpus, stopwords="en", show_progress=False)
                retriever = bm25s.BM25()
                retriever.index(tokenized, show_progress=False)
                self._bm25_retriever = retriever
            else:
                self._bm25_retriever = None

            self._save_bm25_to_disk(self._bm25_retriever, self._bm25_docs)
            self._sync_documents_summary_from_metadatas(metadatas)

    def _sync_documents_summary_from_metadatas(self, metadatas: list[Any]) -> None:
        """Rebuild the lightweight SQLite documents_summary table for O(1) Library loads."""
        grouped: dict[str, dict[str, Any]] = {}
        table_sets: dict[str, set[str]] = {}
        image_sets: dict[str, set[str]] = {}
        table_fallback_counts: dict[str, int] = {}
        image_fallback_counts: dict[str, int] = {}

        for meta in metadatas:
            if not meta:
                continue
            doc_id = meta.get("doc_id")
            if not doc_id:
                continue
            entry = grouped.setdefault(
                doc_id,
                {
                    "doc_id": doc_id,
                    "source": meta.get("source", "unknown"),
                    "source_type": meta.get("source_type", "file"),
                    "file_hash": meta.get("file_hash", ""),
                    "chunk_count": 0,
                    "text_chunks": 0,
                    "table_chunks": 0,
                    "image_chunks": 0,
                    "preview_url": None,
                    "created_at": meta.get("created_at", ""),
                },
            )
            entry["chunk_count"] += 1
            ctype = meta.get("chunk_type", "text")
            if ctype == "table":
                turl = meta.get("table_image_url")
                if turl:
                    table_sets.setdefault(doc_id, set()).add(str(turl))
                    if not entry["preview_url"]:
                        entry["preview_url"] = str(turl)
                else:
                    table_fallback_counts[doc_id] = table_fallback_counts.get(doc_id, 0) + 1
            elif ctype == "image":
                iurl = meta.get("image_url")
                if iurl:
                    image_sets.setdefault(doc_id, set()).add(str(iurl))
                    if not entry["preview_url"]:
                        entry["preview_url"] = str(iurl)
                else:
                    image_fallback_counts[doc_id] = image_fallback_counts.get(doc_id, 0) + 1
            else:
                entry["text_chunks"] += 1

        for doc_id, entry in grouped.items():
            entry["table_chunks"] = len(table_sets.get(doc_id, set())) + table_fallback_counts.get(doc_id, 0)
            entry["image_chunks"] = len(image_sets.get(doc_id, set())) + image_fallback_counts.get(doc_id, 0)

        self._docs_conn.execute("DELETE FROM documents_summary")
        if grouped:
            self._docs_conn.executemany(
                """
                INSERT INTO documents_summary (
                    doc_id, source, source_type, file_hash, chunk_count,
                    text_chunks, table_chunks, image_chunks, preview_url, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        item["doc_id"],
                        item["source"],
                        item["source_type"],
                        item["file_hash"],
                        item["chunk_count"],
                        item["text_chunks"],
                        item["table_chunks"],
                        item["image_chunks"],
                        item["preview_url"],
                        item["created_at"],
                    )
                    for item in grouped.values()
                ],
            )
        self._docs_conn.commit()

    def add_documents(self, docs: list[Document], ids: Optional[list[str]] = None) -> int:
        """Add Document chunks to ChromaDB and refresh the bm25s index."""
        if not docs:
            return 0
        self._chroma.add_documents(documents=docs, ids=ids)
        self.rebuild_bm25()
        return len(docs)

    def find_doc_by_hash(self, file_hash: str) -> Optional[str]:
        """Return an existing doc_id if a document with the given SHA-256 hash exists."""
        if not file_hash:
            return None
        raw = self._chroma.get(where={"file_hash": file_hash}, limit=1, include=["metadatas"])
        metadatas = raw.get("metadatas") or []
        if metadatas:
            return metadatas[0].get("doc_id")
        return None

    def list_documents(self) -> list[DocumentInfo]:
        """Return indexed documents directly from SQLite summary table (sub-millisecond)."""
        with self._lock:
            cur = self._docs_conn.execute(
                """
                SELECT doc_id, source, source_type, file_hash, chunk_count,
                       text_chunks, table_chunks, image_chunks, preview_url, created_at
                FROM documents_summary
                ORDER BY created_at DESC
                """
            )
            rows = cur.fetchall()

        if not rows and self._chroma_count() > 0:
            raw = self._chroma.get(include=["metadatas"])
            with self._lock:
                self._sync_documents_summary_from_metadatas(raw.get("metadatas") or [])
                cur = self._docs_conn.execute(
                    """
                    SELECT doc_id, source, source_type, file_hash, chunk_count,
                           text_chunks, table_chunks, image_chunks, preview_url, created_at
                    FROM documents_summary
                    ORDER BY created_at DESC
                    """
                )
                rows = cur.fetchall()

        return [
            DocumentInfo(
                doc_id=r[0],
                source=r[1],
                source_type=r[2],
                file_hash=r[3],
                chunk_count=r[4],
                text_chunks=r[5],
                table_chunks=r[6],
                image_chunks=r[7],
                preview_url=r[8],
                created_at=r[9],
            )
            for r in rows
        ]

    def delete_document(self, doc_id: str) -> int:
        """Delete all chunks for a doc_id from ChromaDB, remove saved images, and rebuild bm25s."""
        raw = self._chroma.get(where={"doc_id": doc_id}, include=["metadatas"])
        ids = raw.get("ids") or []
        if not ids:
            return 0

        self._chroma.delete(ids=ids)

        settings = get_settings()
        for folder in (settings.images_dir, settings.files_dir):
            for asset_file in folder.glob(f"{doc_id}_*"):
                try:
                    asset_file.unlink(missing_ok=True)
                except OSError as exc:
                    logger.warning("Failed to remove %s: %s", asset_file, exc)
        for p_file in (settings.data_dir / "previews").glob(f"{doc_id}*"):
            try:
                p_file.unlink(missing_ok=True)
            except OSError:
                pass

        try:
            from app.services.tabular import get_tabular_store

            get_tabular_store().delete_doc_tables(doc_id)
        except Exception as exc:
            logger.warning("Failed to drop DuckDB tables for %s: %s", doc_id, exc)

        self.rebuild_bm25()
        return len(ids)

    def _chroma_filter(self, doc_ids: Optional[list[str]]) -> Optional[dict[str, Any]]:
        if not doc_ids:
            return None
        if len(doc_ids) == 1:
            return {"doc_id": doc_ids[0]}
        return {"doc_id": {"$in": doc_ids}}

    def hybrid_search(
        self,
        query: str,
        top_k: int = 15,
        doc_ids: Optional[list[str]] = None,
        alpha: Optional[float] = None,
    ) -> list[Document]:
        """Run weighted RRF hybrid search (ChromaDB + bm25s) with smart table/figure boost."""
        settings = get_settings()
        weight_dense = settings.rrf_alpha if alpha is None else alpha
        weight_sparse = 1.0 - weight_dense

        with self._lock:
            total_docs = len(self._bm25_docs)
            bm25_retriever = self._bm25_retriever
            bm25_docs = list(self._bm25_docs)

        if total_docs == 0:
            return []

        # 1. Dense semantic search (ChromaDB)
        where = self._chroma_filter(doc_ids)
        dense_k = min(top_k, total_docs)
        dense_results = self._chroma.similarity_search(query, k=dense_k, filter=where)

        # 2. Sparse keyword search (bm25s)
        sparse_results: list[Document] = []
        allowed_set = set(doc_ids) if doc_ids else None
        if bm25_retriever is not None:
            fetch_k = min(top_k * 4 if doc_ids else top_k, total_docs)
            query_tokens = bm25s.tokenize(query, stopwords="en", show_progress=False)
            indices, _scores = bm25_retriever.retrieve(query_tokens, k=fetch_k, show_progress=False)
            for idx in indices[0]:
                doc = bm25_docs[int(idx)]
                if allowed_set and doc.metadata.get("doc_id") not in allowed_set:
                    continue
                sparse_results.append(doc)
                if len(sparse_results) >= top_k:
                    break

        # 3. Weighted Reciprocal Rank Fusion (ported from Multi_Model_RAG)
        rrf_k = 60
        scores: dict[str, float] = {}
        doc_map: dict[str, Document] = {}

        def _doc_key(d: Document) -> str:
            doc_id = d.metadata.get("doc_id")
            chunk_idx = d.metadata.get("chunk_index")
            if doc_id is not None and chunk_idx is not None:
                return f"{doc_id}:{chunk_idx}"
            if d.metadata.get("chunk_id"):
                return str(d.metadata["chunk_id"])
            return f"content:{hash(d.page_content)}"

        for rank, doc in enumerate(dense_results):
            key = _doc_key(doc)
            scores[key] = scores.get(key, 0.0) + weight_dense * (1.0 / (rrf_k + rank + 1))
            doc_map[key] = doc

        for rank, doc in enumerate(sparse_results):
            key = _doc_key(doc)
            scores[key] = scores.get(key, 0.0) + weight_sparse * (1.0 / (rrf_k + rank + 1))
            doc_map.setdefault(key, doc)

        ranked_keys = sorted(scores.keys(), key=lambda k: scores[k], reverse=True)[:top_k]
        merged: list[Document] = []
        seen_keys = set(ranked_keys)
        for key in ranked_keys:
            doc = doc_map[key]
            doc.metadata["rrf_score"] = round(scores[key], 6)
            merged.append(doc)

        # 4. Smart Table/Figure Retrieval Boost (ported from Multi_Model_RAG)
        wants_table = bool(_TABLE_QUERY_RE.search(query))
        wants_figure = bool(_FIGURE_QUERY_RE.search(query))
        if wants_table or wants_figure:
            boosted = 0
            for doc in bm25_docs:
                if allowed_set and doc.metadata.get("doc_id") not in allowed_set:
                    continue
                ctype = doc.metadata.get("chunk_type")
                if (wants_table and ctype == "table") or (wants_figure and ctype == "image"):
                    key = _doc_key(doc)
                    if key not in seen_keys:
                        doc.metadata["rrf_score"] = 0.0
                        merged.append(doc)
                        seen_keys.add(key)
                        boosted += 1
                        if boosted >= 5:
                            break

        return merged


_vector_store: Optional[HybridVectorStore] = None
_store_lock = threading.Lock()


def get_vector_store() -> HybridVectorStore:
    """Return the singleton HybridVectorStore instance."""
    global _vector_store
    if _vector_store is None:
        with _store_lock:
            if _vector_store is None:
                _vector_store = HybridVectorStore()
    return _vector_store
