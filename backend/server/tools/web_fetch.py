"""web_fetch tool:宿主侧抓取公开网页并将 HTML 转为 Markdown,带基础 SSRF 防护与大小上限。"""

import asyncio
import ipaddress
import posixpath
import re
import socket
from collections.abc import Awaitable, Callable, Sequence
from html.parser import HTMLParser
from typing import Any
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from .registry import Tool

DEFAULT_MAX_CHARS = 20_000
MIN_MAX_CHARS = 500
MAX_CHARS_LIMIT = 100_000
MAX_RAW_BYTES = 1 * 1024 * 1024  # 1MB:防止大文件/流媒体撑爆后端内存
MAX_REDIRECTS = 5
_MAX_TAG_DEPTH = 256
_RETRY_WITH_EXTRACT_STATUSES = frozenset({403, 429})
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
_DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=10.0)
_SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template", "iframe", "object", "embed"})
_VOID_TAGS = frozenset({
    "area", "base", "br", "col", "embed", "hr", "img", "input",
    "link", "meta", "param", "source", "track", "wbr",
})
_BLOCK_TAGS = frozenset({
    "p", "div", "section", "article", "header", "footer", "main", "nav", "aside", "dt", "dd",
})
_HEADING_TAGS = {"h1": 1, "h2": 2, "h3": 3, "h4": 4, "h5": 5, "h6": 6}
_INLINE_MARKERS = {"strong": "**", "b": "**", "em": "*", "i": "*", "del": "~~", "s": "~~"}
_TEXT_MEDIA_TYPES = frozenset({
    "", "application/json", "application/xml", "application/xhtml+xml", "application/javascript",
})

HostResolver = Callable[[str, int], Awaitable[list[str]]]


def _is_hidden(tag: str, attrs: dict[str, str | None]) -> bool:
    if "hidden" in attrs or (attrs.get("aria-hidden") or "").strip().lower() == "true":
        return True
    if tag == "input" and (attrs.get("type") or "").strip().lower() == "hidden":
        return True
    for decl in (attrs.get("style") or "").split(";"):
        if ":" not in decl:
            continue
        prop, val = decl.split(":", 1)
        prop = prop.strip().lower()
        val = re.sub(r"\s*!important\s*$", "", val.strip().lower())
        if (prop == "display" and val == "none") or (prop == "visibility" and val in ("hidden", "collapse")):
            return True
    return False


class _HTMLToMarkdown(HTMLParser):
    """将常见 HTML 结构转为干净 Markdown,剔除脚本与隐藏元素。"""

    def __init__(self, base_url: str = ""):
        super().__init__(convert_charrefs=True)
        self._base_url = base_url
        self._skip_stack: list[str] = []
        self._in_title = False
        self._title_parts: list[str] = []
        self._root: list[str] = []
        # 嵌套标签缓冲栈:每项为 (tag, parts, meta)
        self._frames: list[tuple[str, list[str], Any]] = []
        self._list_stack: list[list[Any]] = []
        self._table_stack: list[list[list[str]]] = []
        self._in_pre = 0

    def _emit(self, text: str) -> None:
        if not text:
            return
        if self._frames:
            self._frames[-1][1].append(text)
        else:
            self._root.append(text)

    def _push_frame(self, tag: str, meta: Any = None) -> None:
        if len(self._frames) < _MAX_TAG_DEPTH:
            self._frames.append((tag, [], meta))

    def _pop_frame(self, tag: str) -> tuple[str, Any] | None:
        for idx in range(len(self._frames) - 1, -1, -1):
            if self._frames[idx][0] == tag:
                # 畸形未闭合内层标签的内容并回当前帧,不静默丢失文本
                text = ""
                meta = None
                while len(self._frames) - 1 >= idx:
                    _, parts, m = self._frames.pop()
                    text = "".join(parts) + text
                    meta = m
                return text, meta
        return None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        attr_map = {k.lower(): v for k, v in attrs}
        if self._skip_stack:
            if t not in _VOID_TAGS:
                self._skip_stack.append(t)
            return
        if t in _SKIP_TAGS or _is_hidden(t, attr_map):
            if t not in _VOID_TAGS:
                self._skip_stack.append(t)
            return
        if t == "title":
            self._in_title = True
        elif t == "br":
            self._emit("\n")
        elif t == "hr":
            self._emit("\n\n---\n\n")
        elif t in _HEADING_TAGS:
            self._push_frame(t, _HEADING_TAGS[t])
        elif t == "a":
            href = (attr_map.get("href") or "").strip()
            resolved = ""
            if href and not href.startswith("#") and not href.lower().startswith("javascript:"):
                resolved = urljoin(self._base_url, href) if self._base_url else href
            self._push_frame("a", resolved)
        elif t == "pre":
            self._in_pre += 1
            self._push_frame("pre")
        elif t == "code":
            if self._in_pre == 0:
                self._push_frame("code")
        elif t in _INLINE_MARKERS:
            self._push_frame(t, _INLINE_MARKERS[t])
        elif t == "blockquote":
            self._push_frame("blockquote")
        elif t in ("ul", "ol"):
            if not self._list_stack:
                self._emit("\n\n")
            self._list_stack.append([t, 0])
        elif t == "li":
            if self._list_stack:
                kind, count = self._list_stack[-1]
                self._list_stack[-1][1] = count + 1
                indent = "  " * (len(self._list_stack) - 1)
                prefix = f"{count + 1}. " if kind == "ol" else "- "
                self._emit(f"\n{indent}{prefix}")
            else:
                self._emit("\n- ")
        elif t == "table":
            self._table_stack.append([])
        elif t == "tr":
            if self._table_stack:
                self._table_stack[-1].append([])
        elif t in ("th", "td"):
            if self._table_stack:
                if not self._table_stack[-1]:
                    self._table_stack[-1].append([])
                self._push_frame(t)
        elif t in _BLOCK_TAGS:
            self._emit("\n\n" if t == "p" else "\n")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if self._skip_stack:
            return
        if t == "br":
            self._emit("\n")
        elif t == "hr":
            self._emit("\n\n---\n\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if self._skip_stack:
            if t in self._skip_stack:
                while self._skip_stack.pop() != t:
                    pass
            return
        if t == "title":
            self._in_title = False
        elif t in _HEADING_TAGS:
            popped = self._pop_frame(t)
            if popped is not None:
                text = " ".join(popped[0].split())
                if text:
                    self._emit(f"\n\n{'#' * popped[1]} {text}\n\n")
        elif t == "a":
            popped = self._pop_frame("a")
            if popped is not None:
                label = " ".join(popped[0].split())
                href = popped[1]
                if label and href and label != href:
                    self._emit(f"[{label}]({href})")
                elif label or href:
                    self._emit(label or href)
        elif t == "pre":
            if self._in_pre > 0:
                self._in_pre -= 1
            popped = self._pop_frame("pre")
            if popped is not None:
                code = popped[0].strip("\n")
                if code:
                    fence = "````" if "```" in code else "```"
                    self._emit(f"\n\n{fence}\n{code}\n{fence}\n\n")
        elif t == "code":
            if self._in_pre == 0:
                popped = self._pop_frame("code")
                if popped is not None:
                    code = " ".join(popped[0].split())
                    if code:
                        ticks = "``" if "`" in code else "`"
                        self._emit(f"{ticks}{code}{ticks}")
        elif t in _INLINE_MARKERS:
            popped = self._pop_frame(t)
            if popped is not None:
                raw, marker = popped
                inner = raw.strip()
                if inner:
                    lead = " " if raw[:1].isspace() else ""
                    trail = " " if raw[-1:].isspace() else ""
                    self._emit(f"{lead}{marker}{inner}{marker}{trail}")
        elif t == "blockquote":
            popped = self._pop_frame("blockquote")
            if popped is not None:
                lines = [ln.strip() for ln in popped[0].strip().splitlines()]
                if any(lines):
                    quoted = "\n".join(f"> {ln}" if ln else ">" for ln in lines)
                    self._emit(f"\n\n{quoted}\n\n")
        elif t in ("ul", "ol"):
            if self._list_stack:
                self._list_stack.pop()
            if not self._list_stack:
                self._emit("\n\n")
        elif t in ("th", "td"):
            popped = self._pop_frame(t)
            if popped is not None and self._table_stack and self._table_stack[-1]:
                cell = " ".join(popped[0].split()).replace("|", "\\|")
                self._table_stack[-1][-1].append(cell)
        elif t == "table":
            if self._table_stack:
                rows = [r for r in self._table_stack.pop() if r]
                if rows:
                    cols = max(len(r) for r in rows)
                    norm = [r + [""] * (cols - len(r)) for r in rows]
                    lines = [
                        "| " + " | ".join(norm[0]) + " |",
                        "| " + " | ".join("---" for _ in range(cols)) + " |",
                        *("| " + " | ".join(r) + " |" for r in norm[1:]),
                    ]
                    self._emit("\n\n" + "\n".join(lines) + "\n\n")
        elif t in _BLOCK_TAGS:
            self._emit("\n\n" if t == "p" else "\n")

    def handle_data(self, data: str) -> None:
        if self._skip_stack:
            return
        if self._in_title:
            self._title_parts.append(data)
        elif self._in_pre > 0:
            self._emit(data)
        else:
            collapsed = re.sub(r"[ \t\r\n]+", " ", data)
            if collapsed:
                self._emit(collapsed)

    def result(self) -> tuple[str, str]:
        while self._frames:
            _, parts, _ = self._frames.pop()
            self._emit("".join(parts))
        title = " ".join("".join(self._title_parts).split())
        raw = "".join(self._root)
        # 仅清理非围栏代码块内的行尾空白与多余空行,保留代码块缩进
        out_lines: list[str] = []
        in_fence = False
        for line in raw.splitlines():
            stripped = line.strip()
            if stripped.startswith("```"):
                in_fence = not in_fence
                out_lines.append(stripped)
            elif in_fence:
                out_lines.append(line.rstrip())
            else:
                out_lines.append(line.rstrip() if re.match(r"^\s*([-*]|\d+\.)\s", line) else stripped)
        text = re.sub(r"\n{3,}", "\n\n", "\n".join(out_lines)).strip()
        return title, text


def html_to_markdown(html: str, *, base_url: str = "") -> tuple[str, str]:
    parser = _HTMLToMarkdown(base_url=base_url)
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


async def default_resolve(host: str, port: int) -> list[str]:
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(info[4][0] for info in infos))


def parse_block_rule(rule: str) -> tuple[str, str] | None:
    """将域名或 host/path 屏蔽规则规范化为 (host, path_prefix);无效规则返回 None。"""
    cleaned = rule.strip()
    if not cleaned:
        return None
    if "://" not in cleaned:
        cleaned = "https://" + cleaned
    parts = urlsplit(cleaned)
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return None
    raw_path = unquote(parts.path or "").strip("/")
    path = posixpath.normpath("/" + raw_path).lower() if raw_path else ""
    return host, "" if path == "/" else path


def is_blocked_url(url: str, rules: Sequence[str]) -> bool:
    """按域名(含子域)或路径段前缀判断 URL 是否命中屏蔽规则。"""
    if not rules:
        return False
    parts = urlsplit(url.strip())
    host = (parts.hostname or "").lower().rstrip(".")
    if not host:
        return False
    path = posixpath.normpath("/" + unquote(parts.path or "").lstrip("/")).lower()
    for rule in rules:
        parsed = parse_block_rule(rule)
        if parsed is None:
            continue
        rule_host, rule_path = parsed
        if host != rule_host and not host.endswith("." + rule_host):
            continue
        if not rule_path or path == rule_path or path.startswith(rule_path + "/"):
            return True
    return False


async def validate_public_url(
    url: str, resolver: HostResolver, *, blocked_urls: Sequence[str] = (),
) -> str:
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
    if blocked_urls and is_blocked_url(cleaned, blocked_urls):
        raise ValueError(f"blocked url: {host}")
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
    suggest_web_extract: bool = False,
    suggest_view_image: bool = False,
    blocked_urls: Sequence[str] = (),
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
    resolver: HostResolver | None = None,
) -> Tool:
    resolve_host = resolver or default_resolve
    rules = tuple(blocked_urls)

    async def fn(args: dict) -> dict:
        max_chars = max(MIN_MAX_CHARS, min(args.get("max_chars", DEFAULT_MAX_CHARS), MAX_CHARS_LIMIT))
        current_url = await validate_public_url(args["url"], resolve_host, blocked_urls=rules)

        headers = {
            "User-Agent": _USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,text/plain;q=0.8,application/json;q=0.8,*/*;q=0.1",
            "Accept-Language": "en-US,en;q=0.9",
        }
        client = (
            client_factory()
            if client_factory is not None
            else httpx.AsyncClient(timeout=_DEFAULT_TIMEOUT, follow_redirects=False)
        )
        async with client:
            try:
                for _ in range(MAX_REDIRECTS + 1):
                    async with client.stream("GET", current_url, headers=headers, follow_redirects=False) as resp:
                        if resp.is_redirect:
                            location = resp.headers.get("location")
                            if not location:
                                raise RuntimeError("redirect response missing Location header")
                            current_url = await validate_public_url(
                                urljoin(str(resp.url), location), resolve_host, blocked_urls=rules,
                            )
                            continue
                        if resp.status_code >= 400:
                            hint = (
                                " (blocked, rate-limited, or upstream error; retry this URL with web_extract)"
                                if suggest_web_extract and (
                                    resp.status_code in _RETRY_WITH_EXTRACT_STATUSES or resp.status_code >= 500
                                )
                                else ""
                            )
                            raise RuntimeError(f"HTTP {resp.status_code} fetching {resp.url}{hint}")

                        raw_ct = resp.headers.get("content-type", "")
                        media_type = raw_ct.split(";", 1)[0].strip().lower()
                        if not _is_text_media_type(media_type):
                            if suggest_view_image and media_type.startswith("image/"):
                                raise ValueError(
                                    f"unsupported content type: {media_type} (use view_image to inspect images or GIFs)"
                                )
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
                            title, text = html_to_markdown(decoded, base_url=str(resp.url))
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
            except httpx.TimeoutException as e:
                hint = " (retry this URL with web_extract)" if suggest_web_extract else ""
                raise RuntimeError(f"timed out fetching {current_url}{hint}") from e
            except httpx.TransportError as e:
                detail = f": {e}" if str(e) else ""
                hint = " (retry this URL with web_extract)" if suggest_web_extract else ""
                raise RuntimeError(f"{type(e).__name__} fetching {current_url}{detail}{hint}") from e

    description = (
        "Fetch a public http(s) URL directly and return its readable content "
        "({url, status_code, content_type, title, content, truncated}). "
        "HTML pages are converted to Markdown; binary files and private/localhost addresses are rejected."
    )
    if suggest_web_extract:
        description += (
            " If blocked (403/429), a request fails with a 5xx/network/timeout error, or the returned Markdown is an "
            "empty JS shell, switch to web_extract instead of repeatedly retrying web_fetch on the same host."
        )

    return Tool(
        name="web_fetch",
        description=description,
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
