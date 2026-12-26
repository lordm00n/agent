"""web_fetch tool:宿主侧抓取公开网页正文并提取可读文本,带基础 SSRF 防护与大小上限。"""

import asyncio
import ipaddress
import re
import socket
from collections.abc import Awaitable, Callable
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

import httpx

from .registry import Tool

DEFAULT_MAX_CHARS = 20_000
MIN_MAX_CHARS = 500
MAX_CHARS_LIMIT = 100_000
MAX_RAW_BYTES = 1 * 1024 * 1024  # 1MB:防止大文件/流媒体撑爆后端内存
MAX_REDIRECTS = 5
_USER_AGENT = "agent-web-fetch/1.0"
_DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=10.0)
_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template"})
_BLOCK_TAGS = frozenset({
    "p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "h6",
    "section", "article", "header", "footer", "main", "nav", "aside",
    "pre", "blockquote", "dt", "dd", "hr",
})
_TEXT_MEDIA_TYPES = frozenset({
    "", "application/json", "application/xml", "application/xhtml+xml", "application/javascript",
})

HostResolver = Callable[[str, int], Awaitable[list[str]]]


class _HTMLTextExtractor(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self._skip_depth = 0
        self._in_title = False
        self._title_parts: list[str] = []
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS:
            self._skip_depth += 1
        elif t == "title":
            self._in_title = True
        elif self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in _SKIP_TAGS and self._skip_depth > 0:
            self._skip_depth -= 1
        elif t == "title":
            self._in_title = False
        elif self._skip_depth == 0 and t in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_startendtag(self, tag: str, attrs) -> None:
        if self._skip_depth == 0 and tag.lower() in _BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._in_title:
            self._title_parts.append(data)
        else:
            self._parts.append(data)

    def result(self) -> tuple[str, str]:
        title = " ".join("".join(self._title_parts).split())
        lines = [" ".join(line.split()) for line in "".join(self._parts).splitlines()]
        text = re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()
        return title, text


def _extract_html_text(html: str) -> tuple[str, str]:
    parser = _HTMLTextExtractor()
    parser.feed(html)
    parser.close()
    return parser.result()


def _is_public_ip(raw_ip: str) -> bool:
    addr = ipaddress.ip_address(raw_ip)
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return addr.is_global and not addr.is_multicast


def _is_text_media_type(media_type: str) -> bool:
    return (
        media_type in _TEXT_MEDIA_TYPES
        or media_type.startswith("text/")
        or media_type.endswith(("+json", "+xml"))
    )


async def _default_resolve(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


async def _validate_public_url(url: str, resolver: HostResolver) -> str:
    # ponytail: pre-connect DNS check; pin resolved IP in a custom transport if defending against active DNS rebinding.
    cleaned = url.strip()
    parts = urlsplit(cleaned)
    if parts.scheme not in ("http", "https"):
        raise ValueError("url must use http or https")
    if parts.username is not None or parts.password is not None:
        raise ValueError("url must not contain embedded credentials")
    host = parts.hostname
    if not host:
        raise ValueError("url must include a hostname")
    try:
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as e:
        raise ValueError("url has an invalid port") from e

    try:
        ipaddress.ip_address(host)
        ips = [host]
    except ValueError:
        try:
            ips = await resolver(host, port)
        except OSError as e:
            raise ValueError(f"failed to resolve host {host!r}: {e}") from e
    if not ips:
        raise ValueError(f"failed to resolve host {host!r}")
    for ip in ips:
        if not _is_public_ip(ip):
            raise ValueError(f"blocked non-public host: {host}")
    return cleaned


def make_web_fetch_tool(
    *,
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
    resolver: HostResolver | None = None,
) -> Tool:
    resolve_host = resolver or _default_resolve

    async def fn(args: dict) -> dict:
        max_chars = max(MIN_MAX_CHARS, min(args.get("max_chars", DEFAULT_MAX_CHARS), MAX_CHARS_LIMIT))
        current_url = await _validate_public_url(args["url"], resolve_host)

        headers = {
            "User-Agent": _USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,text/plain,application/json;q=0.9,*/*;q=0.1",
        }
        client = (
            client_factory()
            if client_factory is not None
            else httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT, follow_redirects=False)
        )
        async with client:
            for _ in range(MAX_REDIRECTS + 1):
                async with client.stream("GET", current_url, headers=headers, follow_redirects=False) as resp:
                    if resp.is_redirect:
                        location = resp.headers.get("location")
                        if not location:
                            raise RuntimeError("redirect response missing Location header")
                        current_url = await _validate_public_url(urljoin(str(resp.url), location), resolve_host)
                        continue
                    if resp.status_code >= 400:
                        raise RuntimeError(f"HTTP {resp.status_code} fetching {resp.url}")

                    raw_ct = resp.headers.get("content-type", "")
                    media_type = raw_ct.split(";", 1)[0].strip().lower()
                    if not _is_text_media_type(media_type):
                        raise ValueError(f"unsupported content type: {media_type}")

                    chunks: list[bytes] = []
                    total = 0
                    raw_truncated = False
                    async for chunk in resp.aiter_bytes():
                        remaining = MAX_RAW_BYTES - total
                        if len(chunk) > remaining:
                            chunks.append(chunk[:remaining])
                            raw_truncated = True
                            break
                        chunks.append(chunk)
                        total += len(chunk)

                    decoded = b"".join(chunks).decode(resp.encoding or "utf-8", errors="replace")
                    if media_type in ("text/html", "application/xhtml+xml"):
                        title, text = _extract_html_text(decoded)
                    else:
                        title, text = "", decoded.strip()

                    truncated = raw_truncated or len(text) > max_chars
                    return {
                        "url": str(resp.url),
                        "status_code": resp.status_code,
                        "content_type": media_type,
                        "title": title,
                        "content": text[:max_chars],
                        "truncated": truncated,
                    }
            raise RuntimeError(f"too many redirects (max {MAX_REDIRECTS})")

    return Tool(
        name="web_fetch",
        description=(
            "Fetch a public http(s) URL and return its readable text ({url, status_code, content_type, title, content, truncated}). "
            "HTML pages are stripped to plain text; binary files and private/localhost addresses are rejected."
        ),
        parameters={
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "Public http or https URL to fetch"},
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
                "status_code": {"type": "integer"},
                "content_type": {"type": "string"},
                "title": {"type": "string"},
                "content": {"type": "string"},
                "truncated": {"type": "boolean"},
            },
            "required": ["url", "status_code", "content_type", "title", "content", "truncated"],
        },
        fn=fn,
        execution_mode="parallel",
        backgroundable=False,
    )
