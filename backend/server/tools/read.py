"""read tool:沙箱内行式读取,1-based offset/limit 与硬上限。"""

from server.sandbox.workspace import SandboxWorkspace

from .registry import Tool

DEFAULT_MAX_LINES = 2000


def make_read_tool(workspace: SandboxWorkspace, max_lines: int = DEFAULT_MAX_LINES) -> Tool:
    async def fn(args: dict) -> dict:
        path = workspace.resolve(args["path"])
        offset = max(args.get("offset", 1), 1)
        limit = min(args.get("limit", max_lines), max_lines)
        content = await workspace.read_text(path)
        lines = content.splitlines(keepends=True)
        window = lines[offset - 1: offset - 1 + limit]
        truncated = len(lines) > offset - 1 + limit
        return {"path": path, "content": "".join(window), "truncated": truncated}

    return Tool(
        name="read",
        description=(
            "Read a text file inside the sandbox workspace (/workspace), line-based. "
            "offset is 1-based; limit caps lines "
            f"(default/max {max_lines}); truncated=true when more lines remain. "
            "Fails (error) if the file does not exist or the path escapes /workspace."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path relative to /workspace, or absolute inside /workspace"},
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
