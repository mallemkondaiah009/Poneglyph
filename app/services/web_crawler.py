import io
import logging
import re
from pathlib import Path
from typing import Optional
from urllib.parse import parse_qsl, urlencode, urljoin, urlparse, urlunparse
import httpx
from bs4 import BeautifulSoup, Tag
from PIL import Image

logger = logging.getLogger(__name__)

SKIP_EXTENSIONS = {
    ".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
    ".zip", ".tar", ".gz", ".rar", ".7z",
    ".mp3", ".mp4", ".wav", ".avi", ".mov", ".webm",
    ".css", ".js", ".mjs", ".json", ".xml", ".rss", ".atom",
    ".ico", ".svg", ".woff", ".woff2", ".ttf", ".eot",
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tiff",
}

TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "fbclid", "gclid", "mc_cid", "mc_eid", "ref",
}

USER_AGENT = "Poneglyph-RAG-Crawler/2.0 (+https://localhost)"


def _strip_www(host: str) -> str:
    h = host.lower().strip()
    return h[4:] if h.startswith("www.") else h


def normalize_url(url: str) -> str:
    """Normalize a URL for deduplication (strip fragments, tracking params, trailing slash)."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in ("http", "https"):
        return ""
    host = parsed.netloc.lower()
    if not host:
        return ""
    path = re.sub(r"/{2,}", "/", parsed.path or "/")
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
    query_pairs = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if k.lower() not in TRACKING_PARAMS
    ]
    query_pairs.sort()
    query = urlencode(query_pairs)
    return urlunparse((parsed.scheme, host, path, "", query, ""))


def same_site(url: str, root_host: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        return False
    return _strip_www(parsed.netloc) == _strip_www(root_host)


def is_crawlable_link(url: str, root_host: str) -> bool:
    norm = normalize_url(url)
    if not norm or not same_site(norm, root_host):
        return False
    path_lower = urlparse(norm).path.lower()
    for ext in SKIP_EXTENSIONS:
        if path_lower.endswith(ext):
            return False
    return True


async def discover_sitemap_urls(
    client: httpx.AsyncClient,
    root_url: str,
    root_host: str,
    limit: int = 200,
) -> list[str]:
    """Discover same-site page URLs from /sitemap.xml (supports nested <sitemapindex>)."""
    parsed = urlparse(root_url)
    initial_sitemaps = [f"{parsed.scheme}://{parsed.netloc}/sitemap.xml"]
    seen_sitemaps: set[str] = set()
    discovered: list[str] = []
    seen_urls: set[str] = set()

    while initial_sitemaps and len(discovered) < limit:
        sm_url = initial_sitemaps.pop(0)
        if sm_url in seen_sitemaps:
            continue
        seen_sitemaps.add(sm_url)
        try:
            resp = await client.get(sm_url, timeout=8.0)
            if resp.status_code != 200 or "xml" not in resp.headers.get("content-type", "").lower():
                continue
            soup = BeautifulSoup(resp.text, "xml")
            # Handle <sitemapindex> child sitemaps
            for sm_tag in soup.find_all("sitemap"):
                loc = sm_tag.find("loc")
                if loc and loc.get_text():
                    child = loc.get_text().strip()
                    if child not in seen_sitemaps and len(seen_sitemaps) < 10:
                        initial_sitemaps.append(child)
            # Handle <urlset> page URLs
            for url_tag in soup.find_all("url"):
                loc = url_tag.find("loc")
                if not loc:
                    continue
                norm = normalize_url(loc.get_text() or "")
                if norm and norm not in seen_urls and is_crawlable_link(norm, root_host):
                    seen_urls.add(norm)
                    discovered.append(norm)
                    if len(discovered) >= limit:
                        break
        except Exception:
            continue
    return discovered


def _clean_cell(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip().replace("|", "\\|")


def html_table_to_markdown(table: Tag) -> str:
    """Convert an HTML <table> into a clean Markdown pipe table."""
    rows: list[list[str]] = []
    for tr in table.find_all("tr"):
        # Skip nested tables belonging to inner <table>
        if tr.find_parent("table") is not table:
            continue
        cells = tr.find_all(["th", "td"], recursive=False)
        if not cells:
            cells = tr.find_all(["th", "td"])
        vals = [_clean_cell(c.get_text(" ", strip=True)) for c in cells]
        if any(vals):
            rows.append(vals)

    if len(rows) < 2:
        return ""
    col_count = max(len(r) for r in rows)
    if col_count < 2:
        return ""

    norm_rows = [r + [""] * (col_count - len(r)) for r in rows]
    header = "| " + " | ".join(norm_rows[0]) + " |"
    sep = "| " + " | ".join(["---"] * col_count) + " |"
    body = ["| " + " | ".join(r) + " |" for r in norm_rows[1:]]
    return "\n".join([header, sep, *body])


def _extract_structured_text(container: Tag) -> str:
    """Extract readable Markdown-like text preserving headings and list items."""
    lines: list[str] = []
    seen_tables: set[int] = set()
    for el in container.find_all(["h1", "h2", "h3", "h4", "p", "li", "pre", "blockquote", "table"]):
        if el.name == "table":
            seen_tables.add(id(el))
            continue
        # Skip elements inside tables (tables are extracted separately)
        if el.find_parent("table") is not None:
            continue
        text = re.sub(r"\s+", " ", el.get_text(" ", strip=True)).strip()
        if not text:
            continue
        if el.name == "h1":
            lines.append(f"# {text}")
        elif el.name == "h2":
            lines.append(f"## {text}")
        elif el.name in ("h3", "h4"):
            lines.append(f"### {text}")
        elif el.name == "li":
            lines.append(f"- {text}")
        elif el.name == "blockquote":
            lines.append(f"> {text}")
        else:
            lines.append(text)
    if not lines:
        return "\n".join(ln.strip() for ln in container.get_text("\n").splitlines() if ln.strip())
    return "\n".join(lines)


def extract_page_content(html: str, page_url: str, root_host: str) -> dict:
    """Parse an HTML page into title, clean text, Markdown tables, image URLs, and same-site links."""
    soup = BeautifulSoup(html, "lxml")

    title = ""
    if soup.title and soup.title.string:
        title = soup.title.string.strip()
    if not title:
        h1 = soup.find("h1")
        title = h1.get_text(" ", strip=True) if h1 else page_url

    # Discover same-site links BEFORE decomposing <nav>/<header> so we can crawl the full site
    links: list[str] = []
    seen_links: set[str] = set()
    for a in soup.find_all("a", href=True):
        href = a["href"].strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        abs_url = urljoin(page_url, href)
        if is_crawlable_link(abs_url, root_host):
            norm = normalize_url(abs_url)
            if norm and norm not in seen_links:
                seen_links.add(norm)
                links.append(norm)

    # Strip heavy/non-content elements while keeping product/contact sections intact
    for tag in soup(["script", "style", "noscript", "svg", "iframe", "form"]):
        tag.decompose()
    for tag in soup.find_all(["nav", "aside"]):
        tag.decompose()
    for cls_hint in ("cookie", "banner", "modal", "breadcrumb"):
        for tag in soup.find_all(
            class_=lambda c: c and cls_hint in " ".join(c).lower()
            if isinstance(c, list)
            else (c and cls_hint in str(c).lower())
        ):
            if tag.name not in ("body", "main", "article", "html", "footer"):
                tag.decompose()

    main = soup.find("main") or soup.find("article") or soup.body or soup

    # Extract tables and images across the full body (after nav/aside/script cleanup)
    content_root = soup.body or soup

    # Extract tables
    tables: list[dict] = []
    for table in content_root.find_all("table"):
        if table.find_parent("table") is not None:
            continue
        md = html_table_to_markdown(table)
        if md:
            caption_el = table.find("caption")
            caption = _clean_cell(caption_el.get_text(" ", strip=True)) if caption_el else ""
            tables.append({"markdown": md, "caption": caption})

    # Extract candidate images (skip tiny icons / data URIs / SVGs)
    images: list[dict] = []
    seen_imgs: set[str] = set()
    for img in content_root.find_all("img"):
        src = (img.get("src") or img.get("data-src") or img.get("data-original") or "").strip()
        if not src or src.startswith("data:"):
            continue
        abs_src = urljoin(page_url, src)
        parsed_img = urlparse(abs_src)
        if parsed_img.scheme not in ("http", "https"):
            continue
        if parsed_img.path.lower().endswith((".svg", ".ico", ".gif")):
            continue
        # Skip obvious tiny width/height attributes
        try:
            w = int(str(img.get("width", "")).replace("px", "").strip() or 0)
            h = int(str(img.get("height", "")).replace("px", "").strip() or 0)
            if (0 < w < 100) or (0 < h < 100):
                continue
        except ValueError:
            pass
        if abs_src in seen_imgs:
            continue
        seen_imgs.add(abs_src)
        alt = (img.get("alt") or "").strip()
        fig = img.find_parent("figure")
        figcaption = ""
        if fig:
            fc = fig.find("figcaption")
            if fc:
                figcaption = fc.get_text(" ", strip=True)
        images.append({"url": abs_src, "alt": alt, "caption": figcaption})

    # Pin-to-pin extraction: compare trafilatura (clean article prose) with full structured DOM text
    # so marketing/SaaS landing pages never lose feature cards, specs, pricing, or contact info.
    traf_text = ""
    try:
        import trafilatura

        extracted = trafilatura.extract(
            html,
            url=page_url,
            output_format="markdown",
            include_tables=False,  # tables are extracted & chunked separately with exact formatting
            include_links=False,
            include_images=False,
            favor_recall=True,
        )
        if extracted and extracted.strip():
            traf_text = extracted.strip()
    except Exception:
        pass

    bs_text = _extract_structured_text(main)
    if traf_text and len(traf_text) >= len(bs_text) * 0.85:
        text = traf_text
    else:
        text = bs_text or traf_text

    return {
        "url": page_url,
        "title": title,
        "text": text,
        "tables": tables,
        "images": images,
        "links": links,
    }


_SPA_HINTS = (
    'id="root"',
    "id='root'",
    'id="__next"',
    'id="__nuxt"',
    'id="app"',
    "data-reactroot",
    "enable javascript",
    "please enable js",
    "noscript",
)

_BLOCKED_RESOURCE_TYPES = {"stylesheet", "font", "media"}


def looks_like_js_shell(html: str, extracted_text: str) -> bool:
    """Heuristic: true when a page looks like a JS-rendered SPA shell needing headless Chromium."""
    text_len = len((extracted_text or "").strip())
    if text_len >= 280:
        return False
    low = (html or "").lower()
    if text_len < 120:
        return True
    return any(hint in low for hint in _SPA_HINTS)


class SyncBrowserRenderer:
    """Reusable Playwright Chromium session pinned to a dedicated worker thread.

    Explicitly creates a Windows ProactorEventLoop on that thread so Playwright works
    100% reliably even when uvicorn --reload forces WindowsSelectorEventLoopPolicy globally.
    """

    def __init__(self) -> None:
        import concurrent.futures
        import queue
        import threading

        self._queue: queue.Queue = queue.Queue()
        self._thread = threading.Thread(target=self._worker_loop, daemon=True)
        self._started = False
        self._futures_mod = concurrent.futures

    def _start_thread(self) -> None:
        if not self._started:
            self._started = True
            self._thread.start()

    def _worker_loop(self) -> None:
        import asyncio
        import sys

        if sys.platform == "win32":
            loop = asyncio.WindowsProactorEventLoopPolicy().new_event_loop()
        else:
            loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)

        async def _runner() -> None:
            pw = None
            browser = None
            context = None
            try:
                while True:
                    item = await loop.run_in_executor(None, self._queue.get)
                    cmd = item[0]
                    if cmd == "close":
                        fut = item[1]
                        fut.set_result(None)
                        break
                    elif cmd == "render_spa_views":
                        _, url, timeout_ms, max_views, fut = item
                        results: list[tuple[str, str]] = []
                        try:
                            if context is None:
                                from playwright.async_api import async_playwright

                                pw = await async_playwright().start()
                                browser = await pw.chromium.launch(headless=True)
                                context = await browser.new_context(
                                    user_agent=USER_AGENT,
                                    viewport={"width": 1440, "height": 900},
                                )

                                async def _block_heavy2(route) -> None:
                                    if route.request.resource_type in _BLOCKED_RESOURCE_TYPES:
                                        await route.abort()
                                    else:
                                        await route.continue_()

                                await context.route("**/*", _block_heavy2)

                            page = await context.new_page()
                            try:
                                await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                                try:
                                    await page.wait_for_load_state("networkidle", timeout=7000)
                                except Exception:
                                    pass
                                # Bypass splash/intro screens
                                try:
                                    body_len = await page.evaluate("(document.body && document.body.innerText ? document.body.innerText.trim().length : 0)")
                                    if body_len < 150:
                                        clicked = await page.evaluate("""() => {
                                            const targets = ['skip', 'skip intro', 'enter site', 'enter'];
                                            const btns = Array.from(document.querySelectorAll('button, [role="button"], a'));
                                            for (const b of btns) {
                                                const txt = (b.innerText || b.textContent || '').trim().toLowerCase();
                                                if (targets.includes(txt)) { b.click(); return true; }
                                            }
                                            return false;
                                        }""")
                                        if clicked:
                                            await page.wait_for_timeout(1800)
                                        else:
                                            await page.wait_for_timeout(3000)
                                except Exception:
                                    pass

                                # Safely discover non-destructive nav/sidebar/tab buttons
                                labels = await page.evaluate("""(maxViews) => {
                                    const banned = ['delete','remove','logout','log out','sign out','sign in','login','register',
                                                    'submit','save','create','add','new','buy','pay','checkout','reset','clear',
                                                    'skip','close','cancel','theme','dark','light','toggle','export','download','print'];
                                    const candidates = Array.from(document.querySelectorAll('nav button, aside button, [role="tab"]'));
                                    const seen = new Set();
                                    const out = [];
                                    for (const el of candidates) {
                                        const rect = el.getBoundingClientRect();
                                        if (rect.width === 0 || rect.height === 0) continue;
                                        const txt = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                                        if (!txt || txt.length > 42 || seen.has(txt.toLowerCase())) continue;
                                        const low = txt.toLowerCase();
                                        if (banned.some(b => low.includes(b))) continue;
                                        seen.add(low);
                                        out.push(txt);
                                        if (out.length >= maxViews) break;
                                    }
                                    return out;
                                }""", max_views)

                                seen_text_sigs: set[str] = set()
                                cur_sig = (await page.evaluate("document.body ? document.body.innerText.trim().slice(0, 600) : ''")) or ""
                                seen_text_sigs.add(cur_sig)
                                for label in (labels or []):
                                    try:
                                        clicked = await page.evaluate("""(targetLabel) => {
                                            const candidates = Array.from(document.querySelectorAll('nav button, aside button, [role="tab"]'));
                                            for (const el of candidates) {
                                                const txt = (el.innerText || el.textContent || '').replace(/\\s+/g, ' ').trim();
                                                if (txt === targetLabel) { el.click(); return true; }
                                            }
                                            return false;
                                        }""", label)
                                        if not clicked:
                                            continue
                                        await page.wait_for_timeout(650)
                                        sig = (await page.evaluate("document.body ? document.body.innerText.trim().slice(0, 600) : ''")) or ""
                                        if not sig or sig in seen_text_sigs:
                                            continue
                                        seen_text_sigs.add(sig)
                                        results.append((label, await page.content()))
                                    except Exception:
                                        continue
                            finally:
                                await page.close()
                        except Exception as exc:
                            logger.warning("SPA view exploration failed for %s: %s", url, exc)
                        fut.set_result(results)
                        continue
                    _, url, timeout_ms, fut = item
                    try:
                        if context is None:
                            from playwright.async_api import async_playwright

                            pw = await async_playwright().start()
                            browser = await pw.chromium.launch(headless=True)
                            context = await browser.new_context(
                                user_agent=USER_AGENT,
                                viewport={"width": 1440, "height": 900},
                            )

                            async def _block_heavy(route) -> None:
                                if route.request.resource_type in _BLOCKED_RESOURCE_TYPES:
                                    await route.abort()
                                else:
                                    await route.continue_()

                            await context.route("**/*", _block_heavy)

                        page = await context.new_page()
                        try:
                            await page.goto(url, wait_until="domcontentloaded", timeout=timeout_ms)
                            try:
                                await page.wait_for_load_state("networkidle", timeout=7000)
                            except Exception:
                                pass

                            # Handle dynamic SPA splash/intro/loading screens (e.g. "Skip" button or timed loader)
                            try:
                                body_len = await page.evaluate("(document.body && document.body.innerText ? document.body.innerText.trim().length : 0)")
                                if body_len < 150:
                                    clicked = await page.evaluate("""() => {
                                        const targets = ['skip', 'skip intro', 'enter site', 'enter'];
                                        const btns = Array.from(document.querySelectorAll('button, [role="button"], a'));
                                        for (const b of btns) {
                                            const txt = (b.innerText || b.textContent || '').trim().toLowerCase();
                                            if (targets.includes(txt)) {
                                                b.click();
                                                return true;
                                            }
                                        }
                                        return false;
                                    }""")
                                    if clicked:
                                        await page.wait_for_timeout(1800)
                                    else:
                                        await page.wait_for_timeout(3000)
                            except Exception:
                                pass

                            try:
                                for frac in (0.35, 0.7, 1.0):
                                    await page.evaluate(f"window.scrollTo(0, document.body.scrollHeight * {frac})")
                                    await page.wait_for_timeout(280)
                                await page.evaluate("window.scrollTo(0, 0)")
                            except Exception:
                                pass
                            fut.set_result(await page.content())
                        finally:
                            await page.close()
                    except Exception as exc:
                        logger.warning("Playwright render failed for %s: %s", url, exc)
                        fut.set_result(None)
            finally:
                try:
                    if context is not None:
                        await context.close()
                    if browser is not None:
                        await browser.close()
                    if pw is not None:
                        await pw.stop()
                except Exception:
                    pass

        try:
            loop.run_until_complete(_runner())
        finally:
            loop.close()

    def render(self, url: str, timeout_ms: int = 18000) -> Optional[str]:
        self._start_thread()
        fut = self._futures_mod.Future()
        self._queue.put(("render", url, timeout_ms, fut))
        return fut.result(timeout=(timeout_ms / 1000.0) + 25.0)

    def render_spa_views(self, url: str, timeout_ms: int = 18000, max_views: int = 15) -> list[tuple[str, str]]:
        """Safely click visible nav/sidebar/tab buttons on button-navigated SPAs and return (label, html) pairs."""
        self._start_thread()
        fut = self._futures_mod.Future()
        self._queue.put(("render_spa_views", url, timeout_ms, max_views, fut))
        return fut.result(timeout=90.0)

    def close(self) -> None:
        if not self._started:
            return
        fut = self._futures_mod.Future()
        self._queue.put(("close", fut))
        try:
            fut.result(timeout=10.0)
        except Exception:
            pass
        self._thread.join(timeout=5.0)
        self._started = False


async def fetch_rendered_html(url: str, timeout_ms: int = 18000) -> Optional[str]:
    """One-shot helper using SyncBrowserRenderer in a worker thread."""
    def _run() -> Optional[str]:
        renderer = SyncBrowserRenderer()
        try:
            return renderer.render(url, timeout_ms=timeout_ms)
        finally:
            renderer.close()

    try:
        return await asyncio.to_thread(_run)
    except Exception as exc:
        logger.warning("Playwright thread render failed for %s: %s", url, exc)
        return None


async def download_web_image(
    client: httpx.AsyncClient,
    image_url: str,
    dest_path: Path,
    min_dim: int = 120,
    min_bytes: int = 4096,
) -> Optional[Path]:
    """Download a web image, validate dimensions/size, and save as PNG."""
    try:
        resp = await client.get(image_url, timeout=10.0)
        if resp.status_code != 200:
            return None
        content_type = resp.headers.get("content-type", "").lower()
        if "image/" not in content_type or "svg" in content_type:
            return None
        raw = resp.content
        if len(raw) < min_bytes or len(raw) > 12 * 1024 * 1024:
            return None
        img = Image.open(io.BytesIO(raw))
        w, h = img.size
        if w < min_dim or h < min_dim:
            return None
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        img.convert("RGB").save(dest_path, format="PNG")
        return dest_path
    except Exception:
        return None
