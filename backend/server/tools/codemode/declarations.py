"""JSON Schema → Python 声明:同一转换同源产出模型看的声明文本与 runner 的 tools.json。

只塑形、不校验:真正的参数校验仍在 dispatcher.validate_args;不支持的构造降级 Any。
"""

import re

_PRIMITIVES = {"string": "str", "integer": "int", "number": "float", "boolean": "bool", "null": "None"}


def _pascal(name: str) -> str:
    return "".join(p[:1].upper() + p[1:] for p in re.split(r"[^0-9a-zA-Z]+", name) if p) or "Value"


class _Renderer:
    def __init__(self):
        self.defs: dict[str, list[str]] = {}  # TypedDict 名 → 字段行

    def type_of(self, schema, hint: str) -> str:
        if not isinstance(schema, dict):
            return "Any"
        if "const" in schema:
            return f"Literal[{schema['const']!r}]"
        if isinstance(schema.get("enum"), list) and schema["enum"]:
            return "Literal[" + ", ".join(repr(v) for v in schema["enum"]) + "]"
        for key in ("anyOf", "oneOf"):
            if isinstance(schema.get(key), list) and schema[key]:
                parts = dict.fromkeys(self.type_of(s, hint) for s in schema[key])
                return " | ".join(parts)
        t = schema.get("type")
        if isinstance(t, list):
            return " | ".join(dict.fromkeys(self._single(schema, x, hint) for x in t))
        if isinstance(t, str):
            return self._single(schema, t, hint)
        if "properties" in schema or "additionalProperties" in schema:
            return self._object(schema, hint)
        return "Any"

    def _single(self, schema: dict, t: str, hint: str) -> str:
        if t in _PRIMITIVES:
            return _PRIMITIVES[t]
        if t == "array":
            items = schema.get("items")
            return f"list[{self.type_of(items, hint + 'Item')}]" if isinstance(items, dict) else "list[Any]"
        if t == "object":
            return self._object(schema, hint)
        return "Any"

    def _object(self, schema: dict, hint: str) -> str:
        props = schema.get("properties")
        if not isinstance(props, dict) or not props:
            addl = schema.get("additionalProperties")
            inner = self.type_of(addl, hint + "Value") if isinstance(addl, dict) else "Any"
            return f"dict[str, {inner}]"
        name = _pascal(hint)
        if name in self.defs:  # 同名已生成:复用(本期工具集小,字段冲突时后者改名)
            base, n = name, 2
            while name in self.defs:
                name = f"{base}{n}"
                n += 1
        required = set(schema.get("required") or [])
        lines = []
        for key, sub in props.items():
            field = self.type_of(sub, f"{name}{_pascal(key)}")
            lines.append(f"    {key}: {field}" if key in required else f"    {key}: NotRequired[{field}]")
        self.defs[name] = lines
        return name


def tool_specs(tools) -> list[dict]:
    """runner 的 tools.json 规格:name + parameters 原样(单一事实源)。"""
    return [{"name": t.name, "parameters": t.parameters} for t in tools]


def _signature_parts(renderer: _Renderer, tool) -> tuple[str, str]:
    props = tool.parameters.get("properties") or {}
    required = set(tool.parameters.get("required") or [])
    params = []
    for key, sub in props.items():
        field = renderer.type_of(sub, f"{tool.name}{_pascal(key)}")
        params.append(f"{key}: {field}" if key in required else f"{key}: {field} | None = None")
    ret = renderer.type_of(tool.output_schema, f"{tool.name}Result") if tool.output_schema else "Any"
    return ", ".join(params), ret


def render_declarations(tools) -> str:
    """渲染 tools/tools_sync 双命名空间声明;TypedDict 定义置于类之前。"""
    renderer = _Renderer()
    parts = [_signature_parts(renderer, t) for t in tools]
    async_sigs = [f"async def {t.name}({f'*, {p}' if p else ''}) -> {r}: ..." for t, (p, r) in zip(tools, parts)]
    sync_sigs = [f"def {t.name}({f'*, {p}' if p else ''}) -> {r}: ..." for t, (p, r) in zip(tools, parts)]
    lines = ["from typing import Any, Literal, NotRequired, TypedDict", ""]
    for name, fields in renderer.defs.items():
        lines.append(f"class {name}(TypedDict):")
        lines.extend(fields)
        lines.append("")
    lines.append("class _Tools:  # tools:异步,可 await / asyncio.gather")
    lines += [f"    {s}" for s in async_sigs] or ["    ..."]
    lines.append("")
    lines.append("class _ToolsSync:  # tools_sync:同步阻塞,同签名同返回")
    lines += [f"    {s}" for s in sync_sigs] or ["    ..."]
    lines.append("")
    lines.append("tools: _Tools")
    lines.append("tools_sync: _ToolsSync")
    return "\n".join(lines)
