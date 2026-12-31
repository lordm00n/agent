"""web_extract tool:宿主侧调用 Tavily Extract API 提取动态/反爬网页 Markdown 正文(API key 仅留后端)。"""

from collections.abc import Callable, Sequence

import httpx

from .registry import Tool
from .web_fetch import (
    DEFAULT_MAX_CHARS,
    MAX_CHARS_LIMIT,
    MIN_MAX_CHARS,
    HostResolver,
    default_resolve,
    is_blocked_url,
    validate_public_url,
)

TAVILY_EXTRACT_URL = "https://api.tavily.com/extract"
_VALID_DEPTHS = ("advanced", "basic")
_DEFAULT_CHUNKS_PER_SOURCE = 3
_DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=35.0, write=10.0, pool=10.0)


def make_web_extract_tool(
    api_key: str,
    *,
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
            "include_images": False,
        }
        if query:
            payload["query"] = query
            payload["chunks_per_source"] = chunks_per_source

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
                return {
                    "url": resolved_url,
                    "content": raw[:max_chars],
                    "truncated": len(raw) > max_chars,
                }

        failed = data.get("failed_results") if isinstance(data, dict) else None
        reason = next(
            (str(f.get("error")).strip() for f in (failed or ()) if isinstance(f, dict) and f.get("error")),
            "no content extracted",
        )
        raise RuntimeError(f"Tavily extract failed: {reason}")

    return Tool(
        name="web_extract",
        description=(
            "Extract readable Markdown content from a public http(s) URL via Tavily Extract ({url, content, truncated}). "
            "Use this when web_fetch fails (403/429/5xx/network/timeout) or returns an empty/JS-rendered shell, "
            "or pass query to extract only the most relevant chunks from a long page."
        ),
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
            },
            "required": ["url", "content", "truncated"],
        },
        fn=fn,
        execution_mode="parallel",
        backgroundable=False,
    )
