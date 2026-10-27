"""edit tool: exact string replacement; old_text must be unique in the file."""

from .utils.path import resolve
from .registry import Tool


def make_edit_tool(cwd: str) -> Tool:
    async def fn(args: dict) -> dict:
        path = resolve(cwd, args["path"])
        with open(path, encoding="utf-8") as f:
            content = f.read()
        old = args["old_text"]
        count = content.count(old)
        if count == 0:
            raise ValueError(f"old_text not found in {path}")
        if count > 1:
            raise ValueError(
                f"old_text appears {count} times in {path}; "
                "include more surrounding lines to make it unique"
            )
        with open(path, "w", encoding="utf-8") as f:
            f.write(content.replace(old, args["new_text"], 1))
        return {"path": path, "applied": True}

    return Tool(
        name="edit",
        description=(
            "Replace exact text in a file. old_text must appear exactly once — "
            "if it matches multiple places, include more surrounding lines. "
            "Read the file first to copy exact text."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path, relative to the workspace root or absolute"},
                "old_text": {"type": "string", "description": "Exact text to replace (must be unique in the file)"},
                "new_text": {"type": "string", "description": "Replacement text"},
            },
            "required": ["path", "old_text", "new_text"],
        },
        fn=fn,
        execution_mode="sequential",  # 读-改-写非原子,并发编辑同文件必丢修改
    )
