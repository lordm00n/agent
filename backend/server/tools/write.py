"""write tool: whole-file overwrite, auto-creates parent directories."""

import os

from .utils.path import resolve
from .registry import Tool


def make_write_tool(cwd: str) -> Tool:
    async def fn(args: dict) -> dict:
        path = resolve(cwd, args["path"])
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(args["content"])
        return {"path": path, "bytes_written": len(args["content"].encode("utf-8"))}

    return Tool(
        name="write",
        description=(
            "Overwrite a file with full new content (replaces it entirely; "
            "creates parent directories). For small edits prefer edit."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path, relative to the workspace root or absolute"},
                "content": {"type": "string", "description": "Full new file content"},
            },
            "required": ["path", "content"],
        },
        fn=fn,
        execution_mode="sequential",  # 写文件有副作用,并发写/读写会竞态(显式声明,默认也是 sequential)
    )
