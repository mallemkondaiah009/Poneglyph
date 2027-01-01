import asyncio
import base64
import io
import logging
import re
from functools import lru_cache
from pathlib import Path
from PIL import Image
from langchain_core.messages import HumanMessage, SystemMessage
from langchain_groq import ChatGroq
from app.config import get_settings

logger = logging.getLogger(__name__)

VISION_OCR_PROMPT = (
    "You are an expert OCR and visual document analyst for a RAG knowledge base. "
    "Analyze this image carefully:\n"
    "1. Transcribe ALL visible text accurately in clean Markdown.\n"
    "2. If there are tables, format them as Markdown pipe tables.\n"
    "3. If this is a chart, diagram, screenshot, or figure, summarize its key data points, "
    "labels, trends, and relationships clearly so a user can search and answer questions from it.\n"
    "Return only the structured Markdown extraction and description."
)

SUMMARY_SYSTEM_PROMPT = (
    "You create concise, keyword-rich searchable descriptions for RAG retrieval.\n"
    "Rules:\n"
    "1. If the content contains an explicit label like 'Table 1', 'Table 3', 'Figure 2', etc., "
    "state it verbatim on the FIRST line as: 'This is Table X: <topic>' or 'This is Figure X: <topic>'.\n"
    "2. Summarize key headers, metrics, entities, numbers, and trends in 2-4 crisp sentences.\n"
    "3. Do NOT invent facts. Return only the summary text."
)


def strip_think_tags(text: str) -> str:
    """Remove <think>...</think> reasoning traces returned by reasoning models."""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    return cleaned if cleaned else text.strip()


@lru_cache
def _get_rapidocr():
    from rapidocr import RapidOCR

    return RapidOCR()


def _run_rapidocr(image_path: Path) -> str:
    """Local offline OCR fallback using RapidOCR (installed with Docling)."""
    engine = _get_rapidocr()
    result = engine(str(image_path))
    lines = getattr(result, "txts", None) or []
    if not lines and isinstance(result, tuple) and result[0]:
        lines = [item[1] for item in result[0] if len(item) > 1]
    text = "\n".join(str(t) for t in lines if t).strip()
    return text or f"[Image: {image_path.name} — no text detected]"


def _encode_image_b64(image_path: Path, max_dim: int = 1800) -> str:
    """Load an image, resize if oversized, and return a base64 PNG string."""
    with Image.open(image_path) as img:
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGB")
        if max(img.size) > max_dim:
            img.thumbnail((max_dim, max_dim), Image.Resampling.LANCZOS)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return base64.b64encode(buf.getvalue()).decode("utf-8")


_groq_vision_unavailable = False
_gemini_vision_unavailable = False


def _groq_key_configured() -> bool:
    settings = get_settings()
    return bool(settings.groq_api_key and settings.groq_api_key != "your_groq_api_key_here")


def _gemini_key_configured() -> bool:
    settings = get_settings()
    return bool(settings.gemini_api_key and settings.gemini_api_key.strip())


@lru_cache
def _get_gemini_client():
    from google import genai

    settings = get_settings()
    return genai.Client(api_key=settings.gemini_api_key)


def _describe_image_with_gemini_sync(image_path: Path, context_hint: str = "") -> str:
    settings = get_settings()
    client = _get_gemini_client()
    image_b64 = _encode_image_b64(image_path)
    prompt = VISION_OCR_PROMPT
    if context_hint:
        prompt += f"\nDocument context: {context_hint}"
    interaction = client.interactions.create(
        model=settings.gemini_model,
        input=[
            {"type": "text", "text": prompt},
            {
                "type": "image",
                "data": image_b64,
                "mime_type": "image/png",
            },
        ],
    )
    return (interaction.output_text or "").strip()


async def describe_image_with_groq(image_path: Path, context_hint: str = "") -> str:
    """Run Vision OCR using Gemini first (if configured), then Groq Vision, then local RapidOCR."""
    global _groq_vision_unavailable, _gemini_vision_unavailable
    settings = get_settings()

    if _gemini_key_configured() and not _gemini_vision_unavailable:
        try:
            text = await asyncio.to_thread(_describe_image_with_gemini_sync, image_path, context_hint)
            if text:
                return strip_think_tags(text)
        except Exception as exc:
            err_msg = str(exc)
            if "401" in err_msg or "403" in err_msg or "API_KEY_INVALID" in err_msg:
                _gemini_vision_unavailable = True
                logger.warning("Gemini API key rejected for vision; falling back for session.")
            else:
                logger.warning("Gemini Vision failed for %s (%s); falling back.", image_path.name, err_msg[:140])

    if _groq_key_configured() and not _groq_vision_unavailable:
        try:
            b64 = _encode_image_b64(image_path)
            llm = ChatGroq(
                model=settings.groq_vision_model,
                api_key=settings.groq_api_key,
                temperature=0.0,
                max_tokens=1500,
                max_retries=0,
            )
            prompt = VISION_OCR_PROMPT
            if context_hint:
                prompt += f"\n\nDocument context: {context_hint}"

            message = HumanMessage(
                content=[
                    {"type": "text", "text": prompt},
                    {
                        "type": "image_url",
                        "image_url": {"url": f"data:image/png;base64,{b64}"},
                    },
                ]
            )
            response = await llm.ainvoke([message])
            text = response.content if isinstance(response.content, str) else str(response.content)
            text = strip_think_tags(text)
            if text:
                return text
        except Exception as exc:
            err_msg = str(exc)
            if "model_not_found" in err_msg or "404" in err_msg:
                _groq_vision_unavailable = True
                logger.info(
                    "Groq Vision model '%s' not available on this key; switching to local RapidOCR for session.",
                    settings.groq_vision_model,
                )
            else:
                logger.warning(
                    "Groq Vision unavailable for %s (%s); falling back to RapidOCR.",
                    image_path.name,
                    exc,
                )

    try:
        ocr_text = await asyncio.to_thread(_run_rapidocr, image_path)
        prefix = f"[OCR from {context_hint or image_path.name}]\n"
        return prefix + ocr_text
    except Exception as exc:
        logger.warning("RapidOCR fallback failed for %s: %s", image_path.name, exc)
        return f"[Image: {image_path.name}]"


@lru_cache
def _summary_llm() -> ChatGroq:
    """Cached Groq fast LLM client to reuse HTTP connections across ingestion calls."""
    settings = get_settings()
    return ChatGroq(
        model=settings.groq_fast_model,
        api_key=settings.groq_api_key,
        temperature=0.0,
        max_tokens=220,
        max_retries=0,
    )


async def generate_ai_chunk_summary(content: str, chunk_type: str, context_hint: str = "") -> str:
    """Generate a concise AI-enhanced searchable summary (ported from Multi_Model_RAG)."""
    settings = get_settings()
    if not settings.ai_chunk_summaries or not _groq_key_configured():
        return ""

    try:
        llm = _summary_llm()
        prompt = (
            f"Source: {context_hint}\n"
            f"Content type: {chunk_type}\n\n"
            f"CONTENT:\n{content[:3000]}"
        )
        resp = await llm.ainvoke(
            [SystemMessage(content=SUMMARY_SYSTEM_PROMPT), HumanMessage(content=prompt)]
        )
        raw = resp.content if isinstance(resp.content, str) else str(resp.content)
        return strip_think_tags(raw)
    except Exception as exc:
        err_msg = str(exc)
        if "429" in err_msg or "rate_limit_exceeded" in err_msg:
            logger.info("AI chunk summary skipped (%s): Groq RPM limit reached.", chunk_type)
        else:
            logger.warning("AI chunk summary skipped (%s): %s", chunk_type, exc)
        return ""
