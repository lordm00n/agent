"""web_extract tool:宿主侧调用 Tavily Extract API 提取网页 Markdown 正文及图片/GIF/视频资源地址(API key 仅留后端)。"""

import asyncio
from collections.abc import Callable, Sequence
from html.parser import HTMLParser
import posixpath
import re
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from .registry import Tool
from .web_url import (
    MAX_RAW_BYTES,
    MAX_REDIRECTS,
    USER_AGENT,
    HostResolver,
    default_resolve,
    is_blocked_url,
    validate_public_url,
)

TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"
DEFAULT_MAX_CHARS = 20_000
MIN_MAX_CHARS = 500
MAX_CHARS_LIMIT = 100_000
MAX_MEDIA_URLS = 50
_VALID_DEPTHS = ("advanced", "basic")
_DEFAULT_CHUNKS_PER_SOURCE = 3
_DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=35.0, write=10.0, pool=10.0)
_PROBE_TIMEOUT = httpx.Timeout(connect=5.0, read=8.0, write=5.0, pool=5.0)
_PROBE_GRACE_SECONDS = 1.5

_GIF_EXTS = frozenset({".gif"})
_IMAGE_EXTS = frozenset({".png", ".jpg", ".jpeg", ".webp", ".svg", ".avif", ".bmp", ".ico", ".tif", ".tiff"})
_VIDEO_EXTS = frozenset({".mp4", ".webm", ".mov", ".m4v", ".ogv", ".ogg", ".m3u8", ".mpd", ".avi", ".mkv"})
_META_IMAGE_KEYS = frozenset({
    "og:image", "og:image:url", "og:image:secure_url", "twitter:image", "twitter:image:src",
})
_META_VIDEO_KEYS = frozenset({
    "og:video", "og:video:url", "og:video:secure_url", "twitter:player", "twitter:player:stream",
})
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(\s*<?([^\s)>]+)>?(?:\s+[\"'][^\"']*[\"'])?\s*\)")
_MD_LINK_RE = re.compile(r"(?<!!)\[[^\]]*\]\(\s*<?([^\s)>]+)>?(?:\s+[\"'][^\"']*[\"'])?\s*\)")


def _pick_srcset_url(srcset: str) -> str:
    for part in re.split(r",\s+", srcset.strip()):
        tokens = part.strip().split()
        if tokens:
            return tokens[0]
    return ""


def _is_video_embed_url(parts) -> bool:
    host = (parts.hostname or "").lower().rstrip(".")
    path = (parts.path or "").lower()
    if host in ("youtu.be", "www.youtu.be"):
        return len(path.strip("/")) > 0
    if host in ("youtube.com", "www.youtube.com", "m.youtube.com", "youtube-nocookie.com", "www.youtube-nocookie.com"):
        return path.startswith(("/watch", "/embed/", "/shorts/"))
    if host in ("vimeo.com", "www.vimeo.com", "player.vimeo.com"):
        return bool(path.strip("/"))
    if host in ("loom.com", "www.loom.com"):
        return path.startswith(("/embed/", "/share/"))
    if host in ("dailymotion.com", "www.dailymotion.com", "geo.dailymotion.com"):
        return path.startswith(("/embed/", "/video/"))
    if host in ("fast.wistia.net", "player.bilibili.com"):
        return True
    if host in ("bilibili.com", "www.bilibili.com"):
        return path.startswith("/video/")
    return False


def _classify_media_url(
    raw_url: str,
    *,
    base_url: str,
    hint: str | None = None,
    blocked_urls: Sequence[str] = (),
) -> tuple[str, str] | None:
    cleaned = raw_url.strip()
    if not cleaned or cleaned.startswith("#"):
        return None
    lowered = cleaned.lower()
    if lowered.startswith(("data:", "javascript:", "blob:", "mailto:")):
        return None
    resolved = urljoin(base_url, cleaned) if base_url else cleaned
    parts = urlsplit(resolved)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return None
    if blocked_urls and is_blocked_url(resolved, blocked_urls):
        return None
    ext = posixpath.splitext(unquote(parts.path or "").lower())[1]
    if ext in _GIF_EXTS:
        return "gifs", resolved
    if ext in _VIDEO_EXTS or _is_video_embed_url(parts):
        return "videos", resolved
    if ext in _IMAGE_EXTS:
        return "images", resolved
    if hint == "video":
        return "videos", resolved
    if hint == "image":
        return "images", resolved
    return None


class _MediaHTMLParser(HTMLParser):
    """仅提取 HTML 中的图片、GIF、视频与播放器嵌入地址(忽略正文文本)。"""

    def __init__(self, base_url: str = ""):
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self._in_video = 0
        self.items: list[tuple[str, str | None]] = []

    def _inspect_tag(self, tag: str, attrs: list[tuple[str, str | None]], *, self_closing: bool) -> None:
        t = tag.lower()
        amap = {k.lower(): (v or "").strip() for k, v in attrs}
        if t == "base":
            if href := amap.get("href"):
                self.base_url = urljoin(self.base_url, href) if self.base_url else href
            return
        if t == "img":
            src = (
                amap.get("src")
                or amap.get("data-src")
                or amap.get("data-lazy-src")
                or amap.get("data-original")
                or _pick_srcset_url(amap.get("srcset", ""))
            )
            if src:
                self.items.append((src, "image"))
            return
        if t == "video":
            if not self_closing:
                self._in_video += 1
            if src := amap.get("src"):
                self.items.append((src, "video"))
            if poster := amap.get("poster"):
                self.items.append((poster, "image"))
            return
        if t == "source":
            mtype = amap.get("type", "").lower()
            if self._in_video > 0 or mtype.startswith("video/"):
                if src := amap.get("src"):
                    self.items.append((src, "video"))
            else:
                src = amap.get("src") or _pick_srcset_url(amap.get("srcset", ""))
                if src:
                    self.items.append((src, "image"))
            return
        if t in ("iframe", "embed"):
            if src := amap.get("src"):
                self.items.append((src, None))
            return
        if t == "meta":
            key = (amap.get("property") or amap.get("name") or "").lower()
            content = amap.get("content", "")
            if content:
                if key in _META_IMAGE_KEYS:
                    self.items.append((content, "image"))
                elif key in _META_VIDEO_KEYS:
                    self.items.append((content, "video"))
            return
        if t == "a":
            if href := amap.get("href"):
                self.items.append((href, None))

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._inspect_tag(tag, attrs, self_closing=False)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._inspect_tag(tag, attrs, self_closing=True)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "video" and self._in_video > 0:
            self._in_video -= 1


def _extract_markdown_media(markdown: str) -> list[tuple[str, str | None]]:
    items: list[tuple[str, str | None]] = [(m.group(1), "image") for m in _MD_IMAGE_RE.finditer(markdown)]
    items.extend((m.group(1), None) for m in _MD_LINK_RE.finditer(markdown))
    return items


def _collect_media(
    sources: Sequence[tuple[str, Sequence[tuple[str, str | None]]]],
    *,
    blocked_urls: Sequence[str] = (),
) -> dict[str, list[str]]:
    buckets: dict[str, list[str]] = {"images": [], "gifs": [], "videos": []}
    seen: dict[str, set[str]] = {"images": set(), "gifs": set(), "videos": set()}
    for base_url, items in sources:
        for raw_url, hint in items:
            classified = _classify_media_url(raw_url, base_url=base_url, hint=hint, blocked_urls=blocked_urls)
            if classified is None:
                continue
            bucket, resolved = classified
            if resolved not in seen[bucket] and len(buckets[bucket]) < MAX_MEDIA_URLS:
                seen[bucket].add(resolved)
                buckets[bucket].append(resolved)
    return buckets


async def _probe_page_media(
    url: str,
    *,
    resolver: HostResolver,
    blocked_urls: Sequence[str],
    client_factory: Callable[[], httpx.AsyncClient] | None,
) -> tuple[str, str, list[tuple[str, str | None]]]:
    """轻量并行探测页面 HTML 中的媒体标签(含 <video>/<iframe>/<img>)与原始 content-type;任何失败均 fail-open。"""
    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.1",
        "Accept-Language": "en-US,en;q=0.9",
    }
    try:
        current_url = url
        client = (
            client_factory()
            if client_factory is not None
            else httpx.AsyncClient(timeout=_PROBE_TIMEOUT, follow_redirects=False)
        )
        async with client:
            for _ in range(MAX_REDIRECTS + 1):
                async with client.stream("GET", current_url, headers=headers, follow_redirects=False) as resp:
                    if resp.is_redirect:
                        location = resp.headers.get("location")
                        if not location:
                            return "", "", []
                        current_url = await validate_public_url(
                            urljoin(str(resp.url), location), resolver, blocked_urls=blocked_urls,
                        )
                        continue
                    if resp.status_code >= 400:
                        return "", "", []
                    media_type = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
                    final_url = str(resp.url)
                    if media_type not in ("text/html", "application/xhtml+xml"):
                        return final_url, media_type, []
                    chunks: list[bytes] = []
                    total = 0
                    async for chunk in resp.aiter_bytes():
                        remaining = MAX_RAW_BYTES - total
                        if len(chunk) > remaining:
                            chunks.append(chunk[:remaining])
                            break
                        chunks.append(chunk)
                        total += len(chunk)
                    html = b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")
                    parser = _MediaHTMLParser(base_url=final_url)
                    parser.feed(html)
                    parser.close()
                    return parser.base_url or final_url, media_type, parser.items
    except Exception:
        return "", "", []
    return "", "", []


async def _await_probe(probe_task: asyncio.Task) -> tuple[str, str, list[tuple[str, str | None]]]:
    try:
        return await asyncio.wait_for(asyncio.shield(probe_task), timeout=_PROBE_GRACE_SECONDS)
    except Exception:
        return "", "", []


def make_web_extract_tool(
    api_key: str,
    *,
    suggest_view_image: bool = False,
    blocked_urls: Sequence[str] = (),
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
    resolver: HostResolver | None = None,
    endpoint: str = TAVILY_EXTRACT_URL,
) -> Tool:
    resolve_host = resolver or default_resolve
    rules = tuple(blocked_urls)

    async def fn(args: dict) -> dict:
        url = await validate_public_url(args["url"], resolve_host, blocked_urls=rules)
        max_chars = max(MIN_MAX_CHARS, min(args.get("max_chars", DEFAULT_MAX_CHARS), MAX_CHARS_LIMIT))
        extract_depth = args.get("extract_depth", "advanced")
        if extract_depth not in _VALID_DEPTHS:
            raise ValueError(f"extract_depth must be one of {', '.join(_VALID_DEPTHS)}")
        query = (args.get("query") or "").strip()
        chunks_per_source = max(1, min(args.get("chunks_per_source", _DEFAULT_CHUNKS_PER_SOURCE), 5))

        payload: dict = {
            "urls": [url],
            "extract_depth": extract_depth,
            "format": "markdown",
            "include_images": True,
        }
        if query:
            payload["query"] = query
            payload["chunks_per_source"] = chunks_per_source

        probe_task = asyncio.create_task(
            _probe_page_media(url, resolver=resolve_host, blocked_urls=rules, client_factory=client_factory)
        )
        try:
            client = client_factory() if client_factory is not None else httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT)
            async with client:
                resp = await client.post(
                    endpoint,
                    headers={"Authorization": f"Bearer {api_key}"},
                    json=payload,
                )

            if resp.status_code in (401, 403):
                raise RuntimeError("Tavily API key is invalid or unauthorized")
            if resp.status_code == 429:
                raise RuntimeError("Tavily API rate limit or quota exceeded")
            if resp.status_code >= 400:
                raise RuntimeError(f"Tavily extract failed with HTTP {resp.status_code}")

            data = resp.json()
            results = data.get("results") if isinstance(data, dict) else None
            for item in results or ():
                if not isinstance(item, dict):
                    continue
                resolved_url = str(item.get("url") or url)
                if rules and is_blocked_url(resolved_url, rules):
                    raise ValueError(f"blocked url: {resolved_url}")
                raw = str(item.get("raw_content") or "").strip()
                if raw:
                    probe_url, _, html_media = await _await_probe(probe_task)
                    tavily_images = [
                        (u, "image") for u in (item.get("images") or ()) if isinstance(u, str) and u.strip()
                    ]
                    media = _collect_media(
                        [
                            (resolved_url, tavily_images),
                            (resolved_url, _extract_markdown_media(raw)),
                            (probe_url or resolved_url, html_media),
                        ],
                        blocked_urls=rules,
                    )
                    return {
                        "url": resolved_url,
                        "content": raw[:max_chars],
                        "truncated": len(raw) > max_chars,
                        **media,
                    }

            _, probe_type, _ = await _await_probe(probe_task)
            if probe_type.startswith("image/"):
                if suggest_view_image:
                    raise ValueError(
                        f"unsupported content type: {probe_type} (use view_image to inspect images or GIFs)"
                    )
                raise ValueError(f"unsupported content type: {probe_type}")

            failed = data.get("failed_results") if isinstance(data, dict) else None
            reason = next(
                (str(f.get("error")).strip() for f in (failed or ()) if isinstance(f, dict) and f.get("error")),
                "no content extracted",
            )
            raise RuntimeError(f"Tavily extract failed: {reason}")
        finally:
            if not probe_task.done():
                probe_task.cancel()
                try:
                    await probe_task
                except BaseException:
                    pass

    description = (
        "Extract readable Markdown content and media resource URLs (images, gifs, videos) from a public http(s) URL "
        "via Tavily Extract ({url, content, truncated, images, gifs, videos}). "
        "Pass query to rerank and return only the most relevant chunks from a long page. "
        "If extraction fails on a URL, switch to another source or search query instead of retrying the same URL."
    )
    if suggest_view_image:
        description += " For image or animated GIF URLs returned in images/gifs, use view_image to inspect them."

    return Tool(
        name="web_extract",
        description=description,
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Public http or https URL to extract"},
                "extract_depth": {
                    "type": "string",
                    "enum": list(_VALID_DEPTHS),
                    "description": "Extraction depth: advanced (default, better for JS-rendered pages and tables) or basic (faster)",
                },
                "query": {
                    "type": "string",
                    "description": "Optional focus query to rerank and return only the most relevant chunks",
                },
                "chunks_per_source": {
                    "type": "integer",
                    "description": "Number of chunks (1-5, default 3) when query is provided",
                },
                "max_chars": {
                    "type": "integer",
                    "description": f"Maximum characters to return, {MIN_MAX_CHARS}-{MAX_CHARS_LIMIT} (default {DEFAULT_MAX_CHARS})",
                },
            },
            "required": ["url"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "url": {"type": "string"},
                "content": {"type": "string"},
                "truncated": {"type": "boolean"},
                "images": {"type": "array", "items": {"type": "string"}},
                "gifs": {"type": "array", "items": {"type": "string"}},
                "videos": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["url", "content", "truncated", "images", "gifs", "videos"],
        },
        fn=fn,
        execution_mode="parallel",
        backgroundable=False,
    )
