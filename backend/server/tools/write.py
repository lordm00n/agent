"""write tool:沙箱内整文件覆盖,自动建父目录。"""

from server.sandbox.workspace import Workspace

from .registry import Tool


def make_write_tool(workspace: Workspace) -> Tool:
    async def fn(args: dict) -> dict:
        path = workspace.resolve(args["path"])
        await workspace.write_text(path, args["content"])
        return {"path": path, "bytes_written": len(args["content"].encode("utf-8"))}

    if workspace.mode == "local":
        description = (
            f"Overwrite a local file (working directory: {workspace.root}) with full new "
            "content (replaces it entirely; creates parent directories). Relative paths resolve "
            f"against {workspace.root}; absolute paths are allowed. For small edits prefer edit."
        )
        path_desc = f"File path relative to {workspace.root}, or any absolute path"
    else:
        description = (
            "Overwrite a file inside the sandbox workspace (/workspace) with full new "
            "content (replaces it entirely; creates parent directories). For small edits prefer edit."
        )
        path_desc = "File path relative to /workspace, or absolute inside /workspace"

    return Tool(
        name="write",
        description=description,
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": path_desc},
                "content": {"type": "string", "description": "Full new file content"},
            },
            "required": ["path", "content"],
        },
        output_schema={
            "type": "object",
            "properties": {"path": {"type": "string"}, "bytes_written": {"type": "integer"}},
            "required": ["path", "bytes_written"],
        },
        fn=fn,
        execution_mode="sequential",  # 写文件有副作用
    )
