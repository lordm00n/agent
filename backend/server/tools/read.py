"""read tool:沙箱内行式读取,1-based offset/limit 与硬上限。"""

from server.sandbox.workspace import Workspace

from .file_versions import FileGuard
from .registry import Tool

DEFAULT_MAX_LINES = 2000


def make_read_tool(workspace: Workspace, max_lines: int = DEFAULT_MAX_LINES, *, file_guard: FileGuard | None = None) -> Tool:
    async def fn(args: dict) -> dict:
        offset = max(args.get("offset", 1), 1)
        limit = min(args.get("limit", max_lines), max_lines)
        if file_guard is not None:
            return await file_guard.read(args["path"], offset=offset, limit=limit, max_lines=max_lines)
        path = workspace.resolve(args["path"])
        content = await workspace.read_text(path)
        lines = content.splitlines(keepends=True)
        window = lines[offset - 1: offset - 1 + limit]
        truncated = len(lines) > offset - 1 + limit
        return {"path": path, "content": "".join(window), "truncated": truncated}

    if workspace.mode == "local":
        description = (
            f"Read a local text file (working directory: {workspace.root}), line-based. "
            f"Relative paths resolve against {workspace.root}; absolute paths anywhere on the host are allowed. "
            f"offset is 1-based; limit caps lines (default/max {max_lines}); truncated=true when more lines remain."
        )
        path_desc = f"File path relative to {workspace.root}, or any absolute path"
    else:
        description = (
            "Read a text file inside the sandbox workspace (/workspace), line-based. "
            "offset is 1-based; limit caps lines "
            f"(default/max {max_lines}); truncated=true when more lines remain. "
            "Fails (error) if the file does not exist or the path escapes /workspace."
        )
        path_desc = "File path relative to /workspace, or absolute inside /workspace"

    return Tool(
        name="read",
        description=description,
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": path_desc},
                "offset": {"type": "integer", "description": "1-based first line to read (default 1)"},
                "limit": {"type": "integer", "description": f"Max lines to return (default {max_lines})"},
            },
            "required": ["path"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "truncated": {"type": "boolean"},
            },
            "required": ["path", "content", "truncated"],
        },
        fn=fn,
        execution_mode="parallel",  # 纯读取,无副作用
    )
