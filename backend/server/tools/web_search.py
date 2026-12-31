"""web_search tool:宿主侧调用 Tavily REST API 执行联网搜索(API key 仅留后端)。"""

from collections.abc import Callable, Sequence
from datetime import date
import re

import httpx

from .registry import Tool
from .web_url import is_blocked_url, parse_block_rule

TAVILY_SEARCH_URL = "https://api.tavily.com/search"
DEFAULT_MAX_RESULTS = 5
MAX_RESULTS_LIMIT = 10
MAX_CHUNKS_PER_SOURCE = 3
MAX_SNIPPET_CHARS = 4000
_VALID_TOPICS = ("general", "news", "finance")
_VALID_DEPTHS = ("basic", "advanced")
_VALID_TIME_RANGES = ("day", "week", "month", "year")
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_DEFAULT_TIMEOUT = httpx.Timeout(connect=10.0, read=20.0, write=10.0, pool=10.0)


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "…"


def _normalize_domains(raw: Sequence[str] | None, name: str) -> list[str]:
    if not raw:
        return []
    out: list[str] = []
    for item in raw:
        parsed = parse_block_rule(item)
        if parsed is None:
            raise ValueError(f"{name} contains invalid domain: {item!r}")
        host, path = parsed
        out.append(f"{host}{path}")
    return list(dict.fromkeys(out))


def _parse_iso_date(raw: str | None, name: str) -> date | None:
    if raw is None:
        return None
    value = raw.strip()
    if not _DATE_RE.fullmatch(value):
        raise ValueError(f"{name} must be YYYY-MM-DD")
    try:
        return date.fromisoformat(value)
    except ValueError as e:
        raise ValueError(f"{name} must be a valid YYYY-MM-DD date") from e


def make_web_search_tool(
    api_key: str,
    *,
    blocked_urls: Sequence[str] = (),
    client_factory: Callable[[], httpx.AsyncClient] | None = None,
    endpoint: str = TAVILY_SEARCH_URL,
) -> Tool:
    rules = tuple(blocked_urls)
    blocked_domains = list(dict.fromkeys(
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

        time_range = args.get("time_range")
        if time_range is not None and time_range not in _VALID_TIME_RANGES:
            raise ValueError(f"time_range must be one of {', '.join(_VALID_TIME_RANGES)}")
        start_date = _parse_iso_date(args.get("start_date"), "start_date")
        end_date = _parse_iso_date(args.get("end_date"), "end_date")
        if time_range is not None and (start_date is not None or end_date is not None):
            raise ValueError("time_range cannot be combined with start_date or end_date")
        if start_date is not None and end_date is not None and start_date > end_date:
            raise ValueError("start_date must be on or before end_date")

        include_domains = _normalize_domains(args.get("include_domains"), "include_domains")
        for entry in include_domains:
            if rules and is_blocked_url(f"https://{entry}", rules):
                raise ValueError(f"blocked url: {entry}")
        user_exclude = _normalize_domains(args.get("exclude_domains"), "exclude_domains")
        exclude_domains = list(dict.fromkeys([*blocked_domains, *user_exclude]))

        payload: dict = {
            "query": query,
            "max_results": max_results,
            "topic": topic,
            "search_depth": search_depth,
            "include_answer": False,
        }
        if time_range is not None:
            payload["time_range"] = time_range
        if start_date is not None:
            payload["start_date"] = start_date.isoformat()
        if end_date is not None:
            payload["end_date"] = end_date.isoformat()
        if args.get("chunks_per_source") is not None and search_depth == "advanced":
            payload["chunks_per_source"] = max(1, min(args["chunks_per_source"], MAX_CHUNKS_PER_SOURCE))
        if include_domains:
            payload["include_domains"] = include_domains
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
            "For multi-hop questions, break the problem into short, separate sub-queries instead of combining unrelated "
            "clues into one long query. Use include_domains to target authoritative primary sources; if results are "
            "dominated by low-quality SEO or aggregator spam pages, add those domains to exclude_domains or reframe "
            "the sub-query rather than repeatedly tweaking the same query. Use topic='news' for recent events, "
            "time_range or start_date/end_date for date bounds, and web_extract when you need the full text or media URLs of a URL."
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Short, focused search query"},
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
                "chunks_per_source": {
                    "type": "integer",
                    "description": f"Number of content chunks per source, 1-{MAX_CHUNKS_PER_SOURCE} (only applies when search_depth='advanced')",
                },
                "time_range": {
                    "type": "string",
                    "enum": list(_VALID_TIME_RANGES),
                    "description": "Relative recency filter: day, week, month, or year (cannot combine with start_date/end_date)",
                },
                "start_date": {
                    "type": "string",
                    "description": "Filter results published on or after this date (YYYY-MM-DD)",
                },
                "end_date": {
                    "type": "string",
                    "description": "Filter results published on or before this date (YYYY-MM-DD)",
                },
                "include_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Restrict results to these domains or host/path prefixes (e.g. ['pubchem.ncbi.nlm.nih.gov'])",
                },
                "exclude_domains": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Exclude noisy, irrelevant, or SEO-spam domains or host/path prefixes from results",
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
