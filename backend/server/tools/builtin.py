"""Built-in tools."""

from datetime import datetime, timezone

from .bash import make_bash_tool
from .edit import make_edit_tool
from .read import make_read_tool
from .registry import Tool, ToolRegistry
from .write import make_write_tool

# skills 是独立领域包(逻辑住自己的包,见 backend-logic-placement),这里只做注册
from ..skills.tool import make_skill_tool


def _get_current_time(args: dict) -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_registry(cwd: str) -> ToolRegistry:
    """Register all built-in tools, file tools bound to cwd."""
    reg = ToolRegistry()
    reg.register(
        Tool(
            name="get_current_time",
            description="Get the current UTC time in ISO 8601 format.",
            parameters={"type": "object", "properties": {}, "required": []},
            fn=_get_current_time,
            execution_mode="parallel",  # 无状态纯函数
        )
    )
    for make in (make_read_tool, make_bash_tool, make_edit_tool, make_write_tool, make_skill_tool):
        reg.register(make(cwd))
    return reg
