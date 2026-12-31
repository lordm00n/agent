"""ToolRegistry:薄适配层 —— 按上下文生成 LLM schemas,execute() 委托
ToolDispatcher 后序列化为既有 {result}/{error} JSON 字符串(spec §3)。
agent/loop.py 的接口与消息落库契约不变。"""

import json

from .dispatcher import ExecutionContext, ExecutionMode, Tool, ToolDispatcher

__all__ = ["Tool", "ToolRegistry", "ExecutionContext", "ExecutionMode"]


def _error(message: str) -> str:
    return json.dumps({"error": message}, ensure_ascii=False)


class ToolRegistry:
    def __init__(self, dispatcher: ToolDispatcher | None = None):
        self._dispatcher = dispatcher or ToolDispatcher()

    @property
    def dispatcher(self) -> ToolDispatcher:
        return self._dispatcher

    @property
    def _tools(self):  # 兼容既有测试对注册表的 introspection
        return self._dispatcher.tools

    def register(self, tool: Tool) -> None:
        self._dispatcher.register(tool)

    def execution_mode(self, name: str) -> ExecutionMode | None:
        """工具声明的并发模式;未知工具返回 None(loop 视同 parallel,由 execute 兜底成 error)。"""
        return self._dispatcher.execution_mode(name)

    def schemas(self) -> list[dict]:
        """OpenAI `tools` parameter format."""
        return self._dispatcher.schemas()

    def begin_tool_batch(self) -> None:
        tracker = self._dispatcher.context.file_tracker
        if tracker is not None:
            tracker.begin_batch()

    def end_tool_batch(self) -> None:
        tracker = self._dispatcher.context.file_tracker
        if tracker is not None:
            tracker.end_batch()

    async def execute(self, name: str, args: dict, *, tool_call_id: str | None = None) -> str:
        """Run a tool via dispatcher; every failure becomes an error JSON string for the model."""
        result, _ = await self.execute_with_attachments(name, args, tool_call_id=tool_call_id)
        return result

    async def execute_with_attachments(
        self, name: str, args: dict, *, tool_call_id: str | None = None,
    ) -> tuple[str, list[dict] | None]:
        """Run a tool and return (json_result, optional_lightweight_attachments)."""
        if type(self).execute is not ToolRegistry.execute:
            return await self.execute(name, args, tool_call_id=tool_call_id), None
        outcome = await self._dispatcher.dispatch(name, args, tool_call_id=tool_call_id)
        if not outcome.ok:
            payload: dict = {"error": outcome.error or f"tool {name} failed"}
            if outcome.meta:
                payload["meta"] = outcome.meta
            return json.dumps(payload, ensure_ascii=False), None
        if outcome.backgrounded:
            return json.dumps(outcome.value, ensure_ascii=False), outcome.attachments
        return json.dumps({"result": outcome.value}, ensure_ascii=False), outcome.attachments
