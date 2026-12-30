import logging
from functools import lru_cache
from typing import Any
from langchain_core.documents import Document
from app.config import get_settings

logger = logging.getLogger(__name__)


@lru_cache
def _get_flashrank_ranker():
    from flashrank import Ranker

    settings = get_settings()
    cache_dir = settings.data_dir / "flashrank_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)
    return Ranker(model_name="ms-marco-MiniLM-L-12-v2", cache_dir=str(cache_dir))


@lru_cache
def _get_bge_cross_encoder():
    from sentence_transformers import CrossEncoder

    settings = get_settings()
    try:
        return CrossEncoder(
            settings.bge_reranker_model,
            device="cpu",
            local_files_only=True,
        )
    except Exception:
        return CrossEncoder(settings.bge_reranker_model, device="cpu")


def rerank_documents(
    query: str,
    docs: list[Document],
    top_n: int | None = None,
) -> list[tuple[Document, float]]:
    """Rerank candidate documents using FlashRank or BGE CrossEncoder.

    Returns a list of (Document, score) tuples sorted by descending relevance.
    """
    if not docs:
        return []

    settings = get_settings()
    limit = top_n or settings.rerank_top_n
    provider = settings.reranker_provider.lower().strip()

    if provider == "none":
        return [(doc, float(doc.metadata.get("rrf_score", 0.0))) for doc in docs[:limit]]

    try:
        if provider == "bge":
            encoder = _get_bge_cross_encoder()
            pairs = [(query, doc.page_content) for doc in docs]
            scores = encoder.predict(pairs)
            scored = sorted(
                zip(docs, [float(s) for s in scores]),
                key=lambda item: item[1],
                reverse=True,
            )
            return scored[:limit]

        # Default: FlashRank (fast CPU ONNX)
        from flashrank import RerankRequest

        ranker = _get_flashrank_ranker()
        passages: list[dict[str, Any]] = [
            {"id": idx, "text": doc.page_content}
            for idx, doc in enumerate(docs)
        ]
        results = ranker.rerank(RerankRequest(query=query, passages=passages))
        scored: list[tuple[Document, float]] = []
        for res in results[:limit]:
            idx = int(res["id"])
            score = float(res["score"])
            scored.append((docs[idx], score))
        return scored
    except Exception as exc:
        logger.warning("Reranker (%s) failed, falling back to RRF order: %s", provider, exc)
        return [(doc, float(doc.metadata.get("rrf_score", 0.0))) for doc in docs[:limit]]
