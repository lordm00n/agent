"""Tool registry: schemas for the API, execution with error containment."""

import inspect
import json
from dataclasses import dataclass
from typing import Any, Callable, Literal

ExecutionMode = Literal["parallel", "sequential"]


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    fn: Callable[[dict], Any]
    # 默认 sequential(保守):新工具忘声明时自动走串行安全路径;
    # 只有确认与其他调用并发不会产生副作用冲突的工具才标 parallel
    execution_mode: ExecutionMode = "sequential"


_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
}


def _error(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False)


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    def execution_mode(self, name: str) -> ExecutionMode | None:
        """工具声明的并发模式;未知工具返回 None(loop 视同 parallel,由 execute 兜底成 error)。"""
        tool = self._tools.get(name)
        return tool.execution_mode if tool else None

    def schemas(self) -> list[dict]:
        """OpenAI `tools` parameter format."""
        return [
            {
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description,
                    "parameters": t.parameters,
                },
            }
            for t in self._tools.values()
        ]

    async def execute(self, name: str, args: dict) -> str:
        """Run a tool; every failure becomes an error JSON string for the model."""
        tool = self._tools.get(name)
        if tool is None:
            return _error(f"unknown tool: {name}")
        problem = _validate(args, tool.parameters)
        if problem:
            return _error(problem)
        try:
            result = tool.fn(args)
            if inspect.isawaitable(result):
                result = await result
            return json.dumps({"result": result}, ensure_ascii=False)
        except Exception as e:
            return _error(f"tool {name} failed: {e}")


def _validate(args: dict, schema: dict) -> str | None:
    """Check required keys and basic types; return problem text or None."""
    props = schema.get("properties", {})
    for key in schema.get("required", []):
        if key not in args:
            return f"missing required argument: {key}"
    for key, value in args.items():
        expected = props.get(key, {}).get("type")
        check = _TYPE_CHECKS.get(expected)
        if check and not check(value):
            return f"argument {key} must be of type {expected}"
    return None
