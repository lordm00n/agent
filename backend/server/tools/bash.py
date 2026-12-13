"""bash tool:沙箱内命令执行,超时与输出截断契约保持既有。"""

from server.sandbox.workspace import Workspace

from .registry import Tool

DEFAULT_TIMEOUT = 30
DEFAULT_MAX_OUTPUT = 64 * 1024


def make_bash_tool(workspace: Workspace, timeout: float = DEFAULT_TIMEOUT, max_output: int = DEFAULT_MAX_OUTPUT) -> Tool:
    async def fn(args: dict) -> dict:
        cmd_timeout = args.get("timeout_seconds", timeout)
        exit_code, output = await workspace.run(args["command"], cmd_timeout)
        truncated = len(output) > max_output
        if truncated:
            output = output[:max_output] + "\n[output truncated]"
        return {"exit_code": exit_code, "output": output, "truncated": truncated}

    location = (
        f"locally in {workspace.root}"
        if workspace.mode == "local"
        else "inside the sandbox workspace (/workspace)"
    )

    return Tool(
        name="bash",
        description=(
            f"Run a shell command {location} and return "
            "{exit_code, output} with stdout+stderr merged. "
            f"Kills the process after timeout_seconds (default {DEFAULT_TIMEOUT}s). "
            f"Output beyond {DEFAULT_MAX_OUTPUT // 1024}KB is truncated."
        ),
        parameters={
            "type": "object",
            "properties": {
                "command": {"type": "string", "description": "Shell command to run"},
                "timeout_seconds": {"type": "number", "description": f"Kill after this many seconds (default {DEFAULT_TIMEOUT})"},
            },
            "required": ["command"],
        },
        output_schema={
            "type": "object",
            "properties": {
                "exit_code": {"type": ["integer", "null"]},
                "output": {"type": "string"},
                "truncated": {"type": "boolean"},
            },
            "required": ["exit_code", "output", "truncated"],
        },
        fn=fn,
        execution_mode="sequential",  # 任意副作用
        backgroundable=True,
    )
