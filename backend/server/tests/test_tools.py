"""tools 模块:工具注册表与内置工具。"""

import json

import pytest

from server.sandbox.workspace import LocalWorkspaceBackend, SandboxWorkspace
from server.tools.bash import make_bash_tool
from server.tools.builtin import default_registry
from server.tools.edit import make_edit_tool
from server.tools.read import make_read_tool
from server.tools.registry import Tool, ToolRegistry
from server.tools.write import make_write_tool


def _ws(tmp_path) -> SandboxWorkspace:
    """本地模拟沙箱工作区:根逻辑路径 /workspace,物理目录是 tmp_path。"""
    return SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")


# 注册表输出的 schema 必须符合 OpenAI tools 参数格式:
# [{type: function, function: {name, description, parameters}}]
def test_registry_schemas_match_openai_format(tmp_path):
    schemas = default_registry(str(tmp_path)).schemas()
    assert schemas[0]["type"] == "function"
    fn = schemas[0]["function"]
    assert fn["name"] == "get_current_time"
    assert "description" in fn
    assert fn["parameters"]["type"] == "object"
    # 验收标准:全部内置工具注册(5 个文件/系统工具 + skill + codemode)
    assert {s["function"]["name"] for s in schemas} == {
        "get_current_time", "read", "bash", "edit", "write", "skill", "codemode"
    }


# 调用不存在的工具:返回 error 结果(回给模型),而不是抛异常炸循环
async def test_execute_unknown_tool_returns_error(tmp_path):
    result = json.loads(await default_registry(str(tmp_path)).execute("nope", {}))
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
async def test_builtin_get_current_time(tmp_path):
    result = json.loads(await default_registry(str(tmp_path)).execute("get_current_time", {}))
    assert "T" in result["result"]


# 并发模式默认值:Tool 不显式传 execution_mode 时是 sequential ——
# 保守默认,新工具忘声明自动走串行安全路径
def test_execution_mode_defaults_to_sequential():
    tool = Tool(
        name="t",
        description="t",
        parameters={"type": "object", "properties": {}, "required": []},
        fn=lambda args: None,
    )
    assert tool.execution_mode == "sequential"


# 内置工具的并发声明:只读工具(read/skill/get_current_time)可并发,
# codemode 为 parallel(否则 dispatcher 串行锁被脚本全程占用导致嵌套自锁),
# 有副作用的(write/edit/bash)必须串行;未知工具名查不到返回 None
def test_builtin_execution_modes(tmp_path):
    reg = default_registry(str(tmp_path))
    for name in ("read", "skill", "get_current_time", "codemode"):
        assert reg.execution_mode(name) == "parallel", name
    for name in ("write", "edit", "bash"):
        assert reg.execution_mode(name) == "sequential", name
    assert reg.execution_mode("nope") is None


# workspace 通过组装入口传给每个文件工具:read 能读到沙箱根下的文件
async def test_default_registry_wires_cwd(tmp_path):
    (tmp_path / "f.txt").write_text("hi\n")
    result = json.loads(await default_registry(str(tmp_path)).execute("read", {"path": "f.txt"}))
    assert result["result"]["content"] == "hi\n"


# --- workspace 路径围栏:一切路径以 /workspace 为界,逃逸拒绝(spec §3) ---


# 相对路径拼到 /workspace,根内绝对路径保留
def test_resolve_relative_joins_workspace(tmp_path):
    ws = _ws(tmp_path)
    assert ws.resolve("a/b.txt") == "/workspace/a/b.txt"
    assert ws.resolve("/workspace/a.txt") == "/workspace/a.txt"


# 规范化后逃出根目录(../ 或根外绝对路径)一律拒绝
def test_resolve_escape_rejected(tmp_path):
    ws = _ws(tmp_path)
    with pytest.raises(ValueError):
        ws.resolve("../x")
    with pytest.raises(ValueError):
        ws.resolve("/etc/hosts")


# --- read ---


def _read_registry(tmp_path, max_lines: int = 2000) -> ToolRegistry:
    reg = ToolRegistry()
    reg.register(make_read_tool(_ws(tmp_path), max_lines=max_lines))
    return reg


async def test_read_returns_content(tmp_path):
    (tmp_path / "f.txt").write_text("hello\nworld\n")
    result = json.loads(await _read_registry(tmp_path).execute("read", {"path": "f.txt"}))
    assert result["result"]["content"] == "hello\nworld\n"
    assert result["result"]["truncated"] is False


async def test_read_offset_limit(tmp_path):
    (tmp_path / "f.txt").write_text("1\n2\n3\n4\n5\n")
    result = json.loads(
        await _read_registry(tmp_path).execute("read", {"path": "f.txt", "offset": 2, "limit": 2})
    )
    assert result["result"]["content"] == "2\n3\n"


async def test_read_truncation_flag(tmp_path):
    (tmp_path / "f.txt").write_text("1\n2\n3\n")
    result = json.loads(await _read_registry(tmp_path, max_lines=2).execute("read", {"path": "f.txt"}))
    assert result["result"]["content"] == "1\n2\n"
    assert result["result"]["truncated"] is True


async def test_read_limit_clamped_to_max(tmp_path):
    (tmp_path / "f.txt").write_text("1\n2\n3\n4\n")
    result = json.loads(
        await _read_registry(tmp_path, max_lines=2).execute("read", {"path": "f.txt", "limit": 99})
    )
    assert result["result"]["content"] == "1\n2\n"
    assert result["result"]["truncated"] is True


async def test_read_missing_file_returns_error(tmp_path):
    result = json.loads(await _read_registry(tmp_path).execute("read", {"path": "nope.txt"}))
    assert "error" in result


# --- write / edit:通用注册助手 ---


def _registry_with(*tools: Tool) -> ToolRegistry:
    reg = ToolRegistry()
    for t in tools:
        reg.register(t)
    return reg


async def test_write_creates_file_with_parent_dirs(tmp_path):
    reg = _registry_with(make_write_tool(_ws(tmp_path)))
    result = json.loads(await reg.execute("write", {"path": "a/b/c.txt", "content": "hi"}))
    assert (tmp_path / "a" / "b" / "c.txt").read_text() == "hi"
    assert result["result"]["bytes_written"] == 2


async def test_write_overwrites_existing(tmp_path):
    (tmp_path / "f.txt").write_text("old")
    await _registry_with(make_write_tool(_ws(tmp_path))).execute("write", {"path": "f.txt", "content": "new"})
    assert (tmp_path / "f.txt").read_text() == "new"


# 路径逃逸 /workspace:write 被围栏拒绝,返回 error 且根外不落文件
async def test_write_parent_escape_rejected(tmp_path):
    reg = _registry_with(make_write_tool(_ws(tmp_path)))
    result = json.loads(await reg.execute("write", {"path": "../escape.txt", "content": "x"}))
    assert "error" in result
    assert not (tmp_path.parent / "escape.txt").exists()


async def test_edit_replaces_unique_text(tmp_path):
    (tmp_path / "f.txt").write_text("aaa\nbbb\nccc\n")
    result = json.loads(
        await _registry_with(make_edit_tool(_ws(tmp_path))).execute(
            "edit", {"path": "f.txt", "old_text": "bbb", "new_text": "BBB"}
        )
    )
    assert (tmp_path / "f.txt").read_text() == "aaa\nBBB\nccc\n"
    assert result["result"]["applied"] is True


async def test_edit_multiple_occurrences_returns_error(tmp_path):
    (tmp_path / "f.txt").write_text("x\nx\n")
    result = json.loads(
        await _registry_with(make_edit_tool(_ws(tmp_path))).execute(
            "edit", {"path": "f.txt", "old_text": "x", "new_text": "y"}
        )
    )
    assert "unique" in result["error"]


async def test_edit_not_found_returns_error(tmp_path):
    (tmp_path / "f.txt").write_text("aaa\n")
    result = json.loads(
        await _registry_with(make_edit_tool(_ws(tmp_path))).execute(
            "edit", {"path": "f.txt", "old_text": "zzz", "new_text": "y"}
        )
    )
    assert "not found" in result["error"]


async def test_edit_missing_file_returns_error(tmp_path):
    result = json.loads(
        await _registry_with(make_edit_tool(_ws(tmp_path))).execute(
            "edit", {"path": "nope.txt", "old_text": "a", "new_text": "b"}
        )
    )
    assert "error" in result


# --- bash ---


async def test_bash_runs_command_in_cwd(tmp_path):
    result = json.loads(
        await _registry_with(make_bash_tool(_ws(tmp_path))).execute("bash", {"command": "echo hi && pwd"})
    )
    assert result["result"]["exit_code"] == 0
    assert "hi" in result["result"]["output"]
    assert str(tmp_path) in result["result"]["output"]


async def test_bash_merges_stderr(tmp_path):
    result = json.loads(
        await _registry_with(make_bash_tool(_ws(tmp_path))).execute(
            "bash", {"command": "echo out; echo err 1>&2"}
        )
    )
    assert "out" in result["result"]["output"]
    assert "err" in result["result"]["output"]


async def test_bash_nonzero_exit_code(tmp_path):
    result = json.loads(
        await _registry_with(make_bash_tool(_ws(tmp_path))).execute("bash", {"command": "exit 3"})
    )
    assert result["result"]["exit_code"] == 3


async def test_bash_timeout_kills_process(tmp_path):
    import time

    start = time.monotonic()
    result = json.loads(
        await _registry_with(make_bash_tool(_ws(tmp_path), timeout=0.3)).execute(
            "bash", {"command": "sleep 30"}
        )
    )
    assert time.monotonic() - start < 5
    assert "timed out" in result["result"]["output"]
    assert result["result"]["exit_code"] != 0


async def test_bash_output_truncated(tmp_path):
    result = json.loads(
        await _registry_with(make_bash_tool(_ws(tmp_path), max_output=10)).execute(
            "bash", {"command": "echo aaaaaaaaaaaaaaaaaaaa"}
        )
    )
    assert result["result"]["truncated"] is True
    assert "output truncated" in result["result"]["output"]
    assert len(result["result"]["output"]) < 40
