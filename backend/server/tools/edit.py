"""edit tool:精确字符串替换;old_text 必须在文件内唯一。"""

from server.sandbox.workspace import Workspace

from .registry import Tool


def make_edit_tool(workspace: Workspace) -> Tool:
    async def fn(args: dict) -> dict:
        path = workspace.resolve(args["path"])
        content = await workspace.read_text(path)
        old = args["old_text"]
        count = content.count(old)
        if count == 0:
            raise ValueError(f"old_text not found in {path}")
        if count > 1:
            raise ValueError(
                f"old_text appears {count} times in {path}; "
                "include more surrounding lines to make it unique"
            )
        await workspace.write_text(path, content.replace(old, args["new_text"], 1))
        return {"path": path, "applied": True}

    if workspace.mode == "local":
        description = (
            f"Replace exact text in a local file (working directory: {workspace.root}). "
            "old_text must appear exactly once — if it matches multiple places, "
            "include more surrounding lines. Read the file first to copy exact text."
        )
        path_desc = f"File path relative to {workspace.root}, or any absolute path"
    else:
        description = (
            "Replace exact text in a file inside the sandbox workspace (/workspace). "
            "old_text must appear exactly once — if it matches multiple places, "
            "include more surrounding lines. Read the file first to copy exact text."
        )
        path_desc = "File path relative to /workspace, or absolute inside /workspace"

    return Tool(
        name="edit",
        description=description,
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": path_desc},
                "old_text": {"type": "string", "description": "Exact text to replace (must be unique in the file)"},
                "new_text": {"type": "string", "description": "Replacement text"},
            },
            "required": ["path", "old_text", "new_text"],
        },
        output_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}, "applied": {"type": "boolean"}},
            "required": ["path", "applied"],
        },
        fn=fn,
        execution_mode="sequential",  # 读-改-写非原子
    )
