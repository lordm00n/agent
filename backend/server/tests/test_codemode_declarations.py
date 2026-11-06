"""codemode 声明转换:JSON Schema → Python 签名/TypedDict,与 tools.json 同源。"""

from server.tools.codemode.declarations import render_declarations, tool_specs
from server.tools.registry import Tool


def _read_tool():
    return Tool(
        name="read",
        description="Read a file.",
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "File path"},
                "offset": {"type": "integer"},
                "kind": {"type": "string", "enum": ["a", "b"]},
                "tags": {"type": "array", "items": {"type": "string"}},
            },
            "required": ["path"],
        },
        fn=lambda a: {},
        output_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string"},
                "content": {"type": "string"},
                "truncated": {"type": "boolean"},
            },
            "required": ["path", "content", "truncated"],
        },
    )


# 必填/可选参数展开为 kwargs 签名,返回对象生成 TypedDict,同步版同签名
def test_render_declarations_kwargs_and_typed_dict():
    text = render_declarations([_read_tool()])
    assert "class ReadResult(TypedDict):" in text
    assert "async def read(*, path: str, offset: int | None = None" in text
    assert "kind: Literal['a', 'b'] | None = None" in text
    assert "tags: list[str] | None = None" in text
    assert "-> ReadResult:" in text
    assert "def read(*, path: str" in text  # tools_sync 同签名
    assert "tools: _Tools" in text and "tools_sync: _ToolsSync" in text


# 不支持的 schema 构造($ref)降级 Any,转换不报错;无 output_schema 返回 Any
def test_render_declarations_degrades_unknown_constructs():
    tool = Tool(
        name="mystery",
        description="m",
        parameters={"type": "object", "properties": {"x": {"$ref": "#/defs/X"}}, "required": ["x"]},
        fn=lambda a: None,
    )
    text = render_declarations([tool])
    assert "x: Any" in text
    assert "-> Any:" in text
    # 无参工具签名是合法的空括号,不能出现孤立的 (*)
    no_args = Tool(name="now", description="n", parameters={"type": "object", "properties": {}, "required": []}, fn=lambda a: "")
    assert "async def now() -> Any:" in render_declarations([no_args])


# tools.json 规格与声明同源:name + parameters 原样保留
def test_tool_specs_carry_name_and_parameters():
    tool = _read_tool()
    assert tool_specs([tool]) == [{"name": "read", "parameters": tool.parameters}]
