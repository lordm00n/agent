"""tools 模块:工具注册表与内置工具。"""

import json

from server.tools.builtin import default_registry
from server.tools.registry import Tool, ToolRegistry


# 注册表输出的 schema 必须符合 OpenAI tools 参数格式:
# [{type: function, function: {name, description, parameters}}]
def test_registry_schemas_match_openai_format():
    schemas = default_registry().schemas()
    assert schemas[0]["type"] == "function"
    fn = schemas[0]["function"]
    assert fn["name"] == "get_current_time"
    assert "description" in fn
    assert fn["parameters"]["type"] == "object"


# 调用不存在的工具:返回 error 结果(回给模型),而不是抛异常炸循环
async def test_execute_unknown_tool_returns_error():
    result = json.loads(await default_registry().execute("nope", {}))
    assert "error" in result


def _echo_registry() -> ToolRegistry:
    reg = ToolRegistry()
    reg.register(
        Tool(
            name="echo",
            description="echo text",
            parameters={
                "type": "object",
                "properties": {"text": {"type": "string"}},
                "required": ["text"],
            },
            fn=lambda args: args["text"],
        )
    )
    return reg


# 缺必填参数:返回 error,让模型补参数重试
async def test_execute_missing_required_arg():
    result = json.loads(await _echo_registry().execute("echo", {}))
    assert "error" in result


# 参数类型错误:同样返回 error(string 类型收到 int)
async def test_execute_wrong_type_arg():
    result = json.loads(await _echo_registry().execute("echo", {"text": 123}))
    assert "error" in result


# 正常调用:成功结果统一为 JSON 字符串 ——
# tool result 消息的 content 字段只接受字符串,所以统一 {result: ...} 编码
async def test_execute_success_returns_json_string():
    result = json.loads(await _echo_registry().execute("echo", {"text": "hello"}))
    assert result == {"result": "hello"}


# 工具函数内部抛异常:异常信息转成 error 结果,循环不中断
async def test_execute_fn_exception_returns_error():
    reg = ToolRegistry()
    reg.register(
        Tool(
            name="boom",
            description="always fails",
            parameters={"type": "object", "properties": {}, "required": []},
            fn=lambda args: 1 / 0,
        )
    )
    result = json.loads(await reg.execute("boom", {}))
    assert "error" in result


# 内置工具 get_current_time:返回形如 2026-10-24T03:32:00 的 ISO 时间
async def test_builtin_get_current_time():
    result = json.loads(await default_registry().execute("get_current_time", {}))
    assert "T" in result["result"]
