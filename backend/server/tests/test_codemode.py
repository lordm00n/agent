"""codemode 端到端:本地后端真跑沙箱子进程,脚本经 WS 桥回调 dispatcher。"""

import asyncio
import json
import time

from server.tools.builtin import default_registry


def _result(raw: str) -> dict:
    return json.loads(raw)["result"]


# 顺序编排:同步写 + 异步读 + print/return 回收,calls 汇总,文件真实落盘
async def test_codemode_sequential_roundtrip(tmp_path):
    reg = default_registry(str(tmp_path))
    code = (
        'tools_sync.write(path="a.txt", content="hello\\nworld")\n'
        'data = await tools.read(path="a.txt")\n'
        'print(data["content"])\n'
        'return {"content": data["content"], "truncated": data["truncated"]}'
    )
    out = _result(await reg.execute("codemode", {"code": code}))
    assert out["status"] == "completed"
    assert out["return_value"] == {"content": "hello\nworld", "truncated": False}
    assert "hello" in out["output"]
    assert [c["name"] for c in out["calls"]] == ["write", "read"]
    assert (tmp_path / "a.txt").read_text() == "hello\nworld"
    # 注入目录执行后清理干净
    assert not list((tmp_path / ".codemode").glob("*")) if (tmp_path / ".codemode").exists() else True


# 并发编排:asyncio.gather 同时读两个文件,结果按序聚合
async def test_codemode_gather_concurrent_reads(tmp_path):
    (tmp_path / "a.txt").write_text("A")
    (tmp_path / "b.txt").write_text("B")
    reg = default_registry(str(tmp_path))
    code = (
        'a, b = await asyncio.gather(tools.read(path="a.txt"), tools.read(path="b.txt"))\n'
        'return a["content"] + b["content"]'
    )
    out = _result(await reg.execute("codemode", {"code": code}))
    assert out["status"] == "completed" and out["return_value"] == "AB"


# 工具失败:脚本内抛 ToolError,可被 try/except 捕获并转成正常返回
async def test_codemode_tool_error_caught_in_script(tmp_path):
    reg = default_registry(str(tmp_path))
    code = (
        "try:\n"
        '    await tools.read(path="nope.txt")\n'
        "except ToolError as e:\n"
        '    return {"caught": True, "msg": str(e)}\n'
        'return {"caught": False}'
    )
    out = _result(await reg.execute("codemode", {"code": code}))
    assert out["status"] == "completed"
    assert out["return_value"]["caught"] is True
    assert "read" in out["return_value"]["msg"]


# 工具失败未捕获:升为 script_error,带错误名与 traceback,已完成调用仍记录
async def test_codemode_tool_error_uncaught_is_script_error(tmp_path):
    reg = default_registry(str(tmp_path))
    out = _result(await reg.execute("codemode", {"code": 'await tools.read(path="nope.txt")'}))
    assert out["status"] == "script_error"
    assert out["error"]["name"] == "ToolError"
    assert "ToolError" in out["error"]["traceback"]
    assert out["calls"][0]["status"] == "error"


# 脚本语法错误:script_error 且错误信息可定位,不经 dispatcher error 通道
async def test_codemode_syntax_error_is_script_error(tmp_path):
    reg = default_registry(str(tmp_path))
    out = _result(await reg.execute("codemode", {"code": "def broken(:"}))
    assert out["status"] == "script_error"
    assert out["error"]["name"] == "SyntaxError"


# 超时:硬超时杀进程,返回 timeout 信封且注入目录已清理
async def test_codemode_timeout_kills_script(tmp_path):
    reg = default_registry(str(tmp_path))
    start = time.monotonic()
    out = _result(await reg.execute("codemode", {"code": "await asyncio.sleep(30)", "timeout_seconds": 1}))
    assert time.monotonic() - start < 10
    assert out["status"] == "timeout"
    assert not list((tmp_path / ".codemode").glob("*")) if (tmp_path / ".codemode").exists() else True


# 递归禁止:沙箱内 tools 不含 codemode,调用它得到脚本错误
async def test_codemode_cannot_call_itself(tmp_path):
    reg = default_registry(str(tmp_path))
    out = _result(await reg.execute("codemode", {"code": 'await tools.codemode(code="return 1")'}))
    assert out["status"] == "script_error"


# 输出上限:print 超 64KB 被截断并带标记
async def test_codemode_output_truncated_at_64k(tmp_path):
    reg = default_registry(str(tmp_path))
    out = _result(await reg.execute("codemode", {"code": 'print("x" * 70000)'}))
    assert out["status"] == "completed"
    assert len(out["output"]) < 70000 and "truncated" in out["output"]


# 返回值上限:return 的 JSON 超 64KB 报脚本错误,提示先落文件
async def test_codemode_oversized_return_is_script_error(tmp_path):
    reg = default_registry(str(tmp_path))
    out = _result(await reg.execute("codemode", {"code": 'return "x" * 70000'}))
    assert out["status"] == "script_error"
    assert "tools.write" in out["error"]["message"]


# 双脚本同 run 并发执行:per-run 锁串行,两者都成功且不自锁(嵌套 sequential 工具可用)
async def test_codemode_concurrent_invocations_serialized(tmp_path):
    reg = default_registry(str(tmp_path))
    code1 = 'tools_sync.write(path="f1.txt", content="x")\nawait asyncio.sleep(0.2)\nreturn 1'
    code2 = 'tools_sync.write(path="f2.txt", content="y")\nawait asyncio.sleep(0.2)\nreturn 2'
    outs = await asyncio.gather(
        reg.execute("codemode", {"code": code1}),
        reg.execute("codemode", {"code": code2}),
    )
    assert all(_result(o)["status"] == "completed" for o in outs)
