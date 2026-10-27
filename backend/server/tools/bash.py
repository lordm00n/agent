"""bash tool: shell command execution with timeout and output cap."""

import asyncio

from .registry import Tool

DEFAULT_TIMEOUT = 30
DEFAULT_MAX_OUTPUT = 64 * 1024


def make_bash_tool(
    cwd: str,
    timeout: float = DEFAULT_TIMEOUT,
    max_output: int = DEFAULT_MAX_OUTPUT,
) -> Tool:
    async def fn(args: dict) -> dict:
        cmd_timeout = args.get("timeout_seconds", timeout)
        proc = await asyncio.create_subprocess_shell(
            args["command"],
            cwd=cwd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), cmd_timeout)
        except asyncio.TimeoutError:
            proc.kill()
            out, _ = await proc.communicate()
            out = out + f"\n[command timed out after {cmd_timeout}s and was killed]".encode()
        output = out.decode("utf-8", errors="replace")
        truncated = len(output) > max_output
        if truncated:
            output = output[:max_output] + "\n[output truncated]"
        return {"exit_code": proc.returncode, "output": output, "truncated": truncated}

    return Tool(
        name="bash",
        description=(
            "Run a shell command in the workspace root and return "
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
        fn=fn,
        execution_mode="sequential",  # 任意副作用(写文件/改环境/起进程),引擎层必须兜底
    )
