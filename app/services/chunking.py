import logging
import re
from functools import lru_cache
from typing import Callable, Optional
from langchain_text_splitters import RecursiveCharacterTextSplitter
from app.config import get_settings

logger = logging.getLogger(__name__)

_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*$")


@lru_cache
def _get_tokenizer():
    """Load the embedding model's tokenizer offline-first for exact token-count chunking."""
    settings = get_settings()
    try:
        from transformers import AutoTokenizer

        return AutoTokenizer.from_pretrained(settings.embedding_model, local_files_only=True)
    except Exception:
        try:
            from transformers import AutoTokenizer

            return AutoTokenizer.from_pretrained(settings.embedding_model)
        except Exception as exc:
            logger.warning("Tokenizer unavailable for token-based chunking (%s); using char length.", exc)
            return None


def _build_token_splitter(max_tokens: int = 320, overlap_tokens: int = 50) -> RecursiveCharacterTextSplitter:
    """Create a splitter sized in embedding-model tokens (fits safely inside BGE's 512-token limit)."""
    tok = _get_tokenizer()
    if tok is not None:
        def _token_len(text: str) -> int:
            return len(tok.encode(text, add_special_tokens=False, truncation=False))

        return RecursiveCharacterTextSplitter(
            chunk_size=max_tokens,
            chunk_overlap=overlap_tokens,
            length_function=_token_len,
            separators=["\n\n", "\n", ". ", " ", ""],
        )

    settings = get_settings()
    return RecursiveCharacterTextSplitter(
        chunk_size=settings.chunk_size,
        chunk_overlap=settings.chunk_overlap,
        separators=["\n\n", "\n", ". ", " ", ""],
    )


def count_tokens(text: str) -> int:
    tok = _get_tokenizer()
    if tok is None:
        return max(1, len(text) // 4)
    return len(tok.encode(text, add_special_tokens=False, truncation=False))


def split_markdown_with_headings(
    text: str,
    max_tokens: int = 320,
    overlap_tokens: int = 50,
    doc_title: str = "",
) -> list[str]:
    """Split Markdown by heading hierarchy and prepend [Section: H1 > H2 > ...] breadcrumbs.

    - Zero LLM calls / zero API cost.
    - Respects section boundaries (never blindly merges unrelated sections).
    - Token-sized to stay comfortably inside BAAI/bge-small-en-v1.5's 512-token context window.
    """
    if not text or not text.strip():
        return []

    splitter = _build_token_splitter(max_tokens=max_tokens, overlap_tokens=overlap_tokens)
    lines = text.splitlines()

    heading_stack: list[tuple[int, str]] = []
    sections: list[tuple[str, str]] = []
    buf: list[str] = []

    def _current_breadcrumb() -> str:
        parts = [title for _, title in heading_stack if title]
        if doc_title and (not parts or parts[0].lower() != doc_title.lower()):
            parts = [doc_title, *parts]
        return " > ".join(parts)

    def _flush() -> None:
        body = "\n".join(buf).strip()
        if body:
            sections.append((_current_breadcrumb(), body))
        buf.clear()

    for line in lines:
        m = _HEADING_RE.match(line.strip())
        if m:
            _flush()
            level = len(m.group(1))
            title = re.sub(r"\s+", " ", m.group(2)).strip()
            # Pop headings of same or deeper level
            while heading_stack and heading_stack[-1][0] >= level:
                heading_stack.pop()
            heading_stack.append((level, title))
            buf.append(line)
        else:
            buf.append(line)
    _flush()

    if not sections:
        return [p.strip() for p in splitter.split_text(text) if p.strip()]

    chunks: list[str] = []
    for breadcrumb, body in sections:
        prefix = f"[Section: {breadcrumb}]\n" if breadcrumb else ""
        # Split body using token-based splitter
        parts = [p.strip() for p in splitter.split_text(body) if p.strip()]
        for part in parts:
            # Skip standalone heading-only micro-chunks if another section immediately follows
            if prefix and part.strip().startswith("#") and "\n" not in part.strip() and len(part.strip()) < 100:
                continue
            chunks.append(f"{prefix}{part}" if prefix else part)

    if not chunks:
        return [p.strip() for p in splitter.split_text(text) if p.strip()]
    return chunks


def split_markdown_parent_child(
    text: str,
    child_tokens: int = 180,
    overlap_tokens: int = 30,
    parent_tokens: int = 680,
    doc_title: str = "",
) -> list[dict[str, str]]:
    """Small-to-Big (Parent-Child) heading-aware chunking.

    Returns list of dicts:
      - content: small crisp child chunk (~180 tokens) WITH [Section: ...] breadcrumb for sharp search
      - parent_content: wider parent section (~680 tokens) WITH breadcrumb passed to the LLM at answer time
    """
    if not text or not text.strip():
        return []

    parents = split_markdown_with_headings(
        text,
        max_tokens=parent_tokens,
        overlap_tokens=60,
        doc_title=doc_title,
    )
    child_splitter = _build_token_splitter(max_tokens=child_tokens, overlap_tokens=overlap_tokens)
    results: list[dict[str, str]] = []

    for parent in parents:
        # Extract breadcrumb header line if present
        breadcrumb = ""
        body = parent
        if parent.startswith("[Section: "):
            nl = parent.find("\n")
            if nl != -1:
                breadcrumb = parent[: nl + 1]
                body = parent[nl + 1 :].strip()

        # Keep metadata payload compact
        parent_capped = parent[:3600]
        children = [c.strip() for c in child_splitter.split_text(body) if c.strip()]
        if not children:
            results.append({"content": parent, "parent_content": parent_capped})
            continue
        for child in children:
            child_full = f"{breadcrumb}{child}" if breadcrumb else child
            results.append({"content": child_full, "parent_content": parent_capped})

    return results
