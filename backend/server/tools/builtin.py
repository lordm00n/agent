"""Built-in tools."""

from datetime import datetime, timezone

from .registry import Tool, ToolRegistry


def _get_current_time(args: dict) -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def default_registry() -> ToolRegistry:
    reg = ToolRegistry()
    reg.register(
        Tool(
            name="get_current_time",
            description="Get the current UTC time in ISO 8601 format.",
            parameters={"type": "object", "properties": {}, "required": []},
            fn=_get_current_time,
        )
    )
    return reg
