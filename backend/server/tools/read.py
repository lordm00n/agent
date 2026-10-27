"""read tool: line-based file reading with 1-based offset/limit and a hard cap."""

from itertools import islice

from .utils.path import resolve
from .registry import Tool

DEFAULT_MAX_LINES = 2000


def make_read_tool(cwd: str, max_lines: int = DEFAULT_MAX_LINES) -> Tool:
    async def fn(args: dict) -> dict:
        path = resolve(cwd, args["path"])
        offset = max(args.get("offset", 1), 1)
        limit = min(args.get("limit", max_lines), max_lines)
        with open(path, encoding="utf-8", errors="replace") as f:
            # islice never holds more than limit+1 lines in memory.
            lines = list(islice(f, offset - 1, offset - 1 + limit + 1))
        truncated = len(lines) > limit
        return {"path": path, "content": "".join(lines[:limit]), "truncated": truncated}

    return Tool(
        name="read",
        description=(
            "Read a text file, line-based. offset is 1-based; limit caps lines "
            f"(default/max {max_lines}); truncated=true when more lines remain. "
            "Fails (error) if the file does not exist."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path, relative to the workspace root or absolute"},
                "offset": {"type": "integer", "description": "1-based first line to read (default 1)"},
                "limit": {"type": "integer", "description": f"Max lines to return (default {max_lines})"},
            },
            "required": ["path"],
        },
        fn=fn,
        execution_mode="parallel",  # 纯读取,无副作用
    )
