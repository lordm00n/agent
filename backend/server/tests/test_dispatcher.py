"""dispatcher 模块:结构化分发、校验、串行锁与 registry 的 JSON 包装契约。"""

import asyncio
import json

from server.tools.dispatcher import ExecutionContext, ToolDispatcher
from server.tools.registry import Tool, ToolRegistry


def _echo_dispatcher():
    d = ToolDispatcher(ExecutionContext(user_id="u", session_id="s"))
    d.register(Tool(name="echo", description="e", parameters={"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]}, fn=lambda a: a["text"]))
    return d


# 正常分发:结构化 outcome ok=True 且带工具返回值
async def test_dispatch_success_outcome():
    outcome = await _echo_dispatcher().dispatch("echo", {"text": "hi"})
    assert outcome.ok is True and outcome.value == "hi" and outcome.error is None


# 未知工具/缺参/类型错:统一 ok=False + error 文案,不抛异常
async def test_dispatch_failures_are_outcomes():
    d = _echo_dispatcher()
    assert (await d.dispatch("nope", {})).ok is False
    assert "missing" in (await d.dispatch("echo", {})).error
    assert "must be of type" in (await d.dispatch("echo", {"text": 1})).error


# 工具内部异常:收敛为 outcome error,文本含工具名
async def test_dispatch_exception_contained():
    d = ToolDispatcher()
    d.register(Tool(name="boom", description="b", parameters={"type": "object", "properties": {}, "required": []}, fn=lambda a: 1 / 0))
    outcome = await d.dispatch("boom", {})
    assert outcome.ok is False and "boom" in outcome.error


# sequential 工具不并发冲突:并发 dispatch 时 fn 执行区间不重叠
async def test_sequential_tools_serialized():
    active = 0
    max_active = 0

    async def fn(args):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        await asyncio.sleep(0.02)
        active -= 1
        return "done"

    d = ToolDispatcher()
    d.register(Tool(name="seq", description="s", parameters={"type": "object", "properties": {}, "required": []}, fn=fn))
    await asyncio.gather(d.dispatch("seq", {}), d.dispatch("seq", {}))
    assert max_active == 1


# output_schema 只供 codemode 声明生成,不泄漏进 LLM 直接 schemas
def test_output_schema_not_in_llm_schemas():
    d = ToolDispatcher()
    d.register(Tool(name="echo", description="e", parameters={"type": "object", "properties": {}, "required": []}, fn=lambda a: 1, output_schema={"type": "integer"}))
    assert "output_schema" not in d.schemas()[0]["function"]
    assert d.tools["echo"].output_schema == {"type": "integer"}


# registry 薄层:execute 仍输出既有 {result}/{error} JSON 字符串(loop 契约不变)
async def test_registry_wraps_outcome_as_json():
    reg = ToolRegistry(_echo_dispatcher())
    assert json.loads(await reg.execute("echo", {"text": "x"})) == {"result": "x"}
    assert "error" in json.loads(await reg.execute("echo", {}))
    assert reg.schemas()[0]["function"]["name"] == "echo"
    assert reg.execution_mode("echo") == "sequential"
    assert reg.execution_mode("nope") is None
