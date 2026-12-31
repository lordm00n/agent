"""web_search tool:宿主侧调用 Tavily REST API 执行联网搜索(API key 仅留后端)。"""

from collections.abc import Callable, Sequence

import httpx

from .registry import Tool
from .web_fetch import is_blocked_url, parse_block_rule

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
DEFAULT_MAX_RESULTS = 5
MAX_RESULTS_LIMIT = 10
MAX_SNIPPET_CHARS = 4000
_VALID_TOPICS = ("general", "news", "finance")
_VALID_DEPTHS = ("basic", "advanced")
_DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=10.0)


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def make_web_search_tool(
    api_key: str,
    *,
    blocked_urls: Sequence[str] = (),
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
    endpoint: str = TAVILY_SEARCH_URL,
) -> Tool:
    rules = tuple(blocked_urls)
    exclude_domains = list(dict.fromkeys(
        parsed[0] for rule in rules if (parsed := parse_block_rule(rule)) is not None and not parsed[1]
    ))

    async def fn(args: dict) -> dict:
        query = args["query"].strip()
        if not query:
            raise ValueError("query must not be empty")
        max_results = max(1, min(args.get("max_results", DEFAULT_MAX_RESULTS), MAX_RESULTS_LIMIT))
        topic = args.get("topic", "general")
        if topic not in _VALID_TOPICS:
            raise ValueError(f"topic must be one of {', '.join(_VALID_TOPICS)}")
        search_depth = args.get("search_depth", "basic")
        if search_depth not in _VALID_DEPTHS:
            raise ValueError(f"search_depth must be one of {', '.join(_VALID_DEPTHS)}")

        payload: dict = {
            "query": query,
            "max_results": max_results,
            "topic": topic,
            "search_depth": search_depth,
            "include_answer": False,
        }
        if exclude_domains:
            payload["exclude_domains"] = exclude_domains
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
            raise RuntimeError(f"Tavily search failed with HTTP {resp.status_code}")

        data = resp.json()
        raw_results = data.get("results") if isinstance(data, dict) else None
        results = []
        for item in raw_results or ():
            if not isinstance(item, dict):
                continue
            item_url = str(item.get("url") or "")
            if rules and is_blocked_url(item_url, rules):
                continue
            raw_score = item.get("score")
            score = float(raw_score) if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool) else None
            results.append({
                "title": str(item.get("title") or ""),
                "url": item_url,
                "content": _truncate(str(item.get("content") or ""), MAX_SNIPPET_CHARS),
                "score": score,
            })
            if len(results) >= max_results:
                break
        return {"query": query, "results": results}

    return Tool(
        name="web_search",
        description=(
            "Search the web via Tavily and return relevant results ({query, results: [{title, url, content, score}]}). "
            "Use topic='news' for recent events; use web_fetch when you need the full text of a returned URL."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Search query"},
                "max_results": {
                    "type": "integer",
                    "description": f"Number of results to return, 1-{MAX_RESULTS_LIMIT} (default {DEFAULT_MAX_RESULTS})",
                },
                "topic": {
                    "type": "string",
                    "enum": list(_VALID_TOPICS),
                    "description": "Search category: general (default), news, or finance",
                },
                "search_depth": {
                    "type": "string",
                    "enum": list(_VALID_DEPTHS),
                    "description": "Search depth: basic (default, 1 credit) or advanced (2 credits, richer snippets)",
                },
            },
            "required": ["query"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "results": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "title": {"type": "string"},
                            "url": {"type": "string"},
                            "content": {"type": "string"},
                            "score": {"type": ["number", "null"]},
                        },
                        "required": ["title", "url", "content", "score"],
                    },
                },
            },
            "required": ["query", "results"],
        },
        fn=fn,
        execution_mode="parallel",
        backgroundable=False,
    )
