"""write tool:沙箱内整文件覆盖,自动建父目录。"""

from server.sandbox.workspace import SandboxWorkspace

from .registry import Tool


def make_write_tool(workspace: SandboxWorkspace) -> Tool:
    async def fn(args: dict) -> dict:
        path = workspace.resolve(args["path"])
        await workspace.write_text(path, args["content"])
        return {"path": path, "bytes_written": len(args["content"].encode("utf-8"))}

    return Tool(
        name="write",
        description=(
            "Overwrite a file inside the sandbox workspace (/workspace) with full new "
            "content (replaces it entirely; creates parent directories). For small edits prefer edit."
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path relative to /workspace, or absolute inside /workspace"},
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
