"""文件并发保护测试:Redis 分布式锁、全量原始字节 SHA-256、读后写/改规则、同批隔离与 codemode 独立基线。"""

import asyncio
import json

import pytest
from fakeredis import FakeAsyncRedis
from redis.exceptions import RedisError

from server.agent.loop import agent_loop
from server.llm.openai_client import Finish, TextDelta, ToolCallDelta
from server.local.workspace import LocalWorkspace
from server.sandbox.workspace import LocalWorkspaceBackend, SandboxWorkspace
from server.tools.builtin import build_registry
from server.tools.dispatcher import ExecutionContext
from server.tools.file_versions import FileVersionTracker


def _ctx(ws, redis, *, session_id="s1", tracker=None):
    return ExecutionContext(
        user_id="u1",
        agent_id="a1",
        session_id=session_id,
        run_id="r1",
        mode=ws.mode,
        workspace=ws,
        redis_client=redis,
        file_tracker=tracker,
    )


def _reg(ws, redis, *, session_id="s1", tracker=None):
    return build_registry(ws, context=_ctx(ws, redis, session_id=session_id, tracker=tracker))


# 场景 1:从未读取过的已存在文件,write 与 edit 均被 READ_REQUIRED 拒绝
async def test_unread_existing_file_rejected_for_write_and_edit(tmp_path):
    (tmp_path / "a.txt").write_text("hello\n", encoding="utf-8")
    redis = FakeAsyncRedis()
    reg = _reg(SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace"), redis)

    w = json.loads(await reg.execute("write", {"path": "a.txt", "content": "new\n"}))
    assert "READ_REQUIRED" in w["error"]
    e = json.loads(await reg.execute("edit", {"path": "a.txt", "old_text": "hello", "new_text": "hi"}))
    assert "READ_REQUIRED" in e["error"]
    assert (tmp_path / "a.txt").read_text(encoding="utf-8") == "hello\n"


# 场景 2:确认不存在的新文件仅允许 write 创建;若被另一执行者抢先创建则报冲突拒绝覆盖
async def test_create_new_file_and_reject_race_overwrite(tmp_path):
    redis = FakeAsyncRedis()
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    reg_a = _reg(ws, redis)
    reg_b = _reg(ws, redis)

    r1 = json.loads(await reg_a.execute("write", {"path": "new.txt", "content": "from A\n"}))
    assert r1["result"]["bytes_written"] == 7

    # B 从未读过 new.txt,尝试直接 write 被拒且不覆盖 A 的内容
    r2 = json.loads(await reg_b.execute("write", {"path": "new.txt", "content": "from B\n"}))
    assert "READ_REQUIRED" in r2["error"]
    assert (tmp_path / "new.txt").read_text(encoding="utf-8") == "from A\n"


# 场景 3:两执行者同读 V1 后竞争修改同一文件,仅一个成功,另一个收到 FILE_CHANGED 且基线不偷偷刷新
async def test_two_executors_competing_write_and_edit_only_one_wins(tmp_path):
    (tmp_path / "shared.py").write_text("line1\nline2\n", encoding="utf-8")
    redis = FakeAsyncRedis()
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    reg_a = _reg(ws, redis)
    reg_b = _reg(ws, redis)

    assert "result" in json.loads(await reg_a.execute("read", {"path": "shared.py"}))
    assert "result" in json.loads(await reg_b.execute("read", {"path": "shared.py"}))

    # A 先修改成功(变为 V2),并可继续基于自己推进后的 V2 再次编辑
    res_a1 = json.loads(await reg_a.execute("edit", {"path": "shared.py", "old_text": "line1", "new_text": "LINE1"}))
    assert res_a1["result"]["applied"] is True

    # B 基于旧版本 V1 写入/编辑均被 FILE_CHANGED 拒绝,且再次直接重试仍然被拒(须显式 read)
    res_b1 = json.loads(await reg_b.execute("edit", {"path": "shared.py", "old_text": "line2", "new_text": "LINE2"}))
    assert "FILE_CHANGED" in res_b1["error"]
    res_b2 = json.loads(await reg_b.execute("write", {"path": "shared.py", "content": "overwrite\n"}))
    assert "FILE_CHANGED" in res_b2["error"]
    assert (tmp_path / "shared.py").read_text(encoding="utf-8") == "LINE1\nline2\n"

    # B 重新 read 获取 V2 后再 edit 成功
    assert "result" in json.loads(await reg_b.execute("read", {"path": "shared.py"}))
    res_b3 = json.loads(await reg_b.execute("edit", {"path": "shared.py", "old_text": "line2", "new_text": "LINE2"}))
    assert res_b3["result"]["applied"] is True
    assert (tmp_path / "shared.py").read_text(encoding="utf-8") == "LINE1\nLINE2\n"


# 场景 4:原始字节哈希对换行符敏感(CRLF vs LF),且片段外变更同样使旧摘要失效
async def test_raw_bytes_crlf_and_out_of_slice_change_detected(tmp_path):
    (tmp_path / "doc.txt").write_bytes(b"l1\nl2\nl3\nl4\n")
    redis = FakeAsyncRedis()
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    reg = _reg(ws, redis)

    # 仅读取前 2 行
    r = json.loads(await reg.execute("read", {"path": "doc.txt", "offset": 1, "limit": 2}))
    assert r["result"]["truncated"] is True

    # 整文件 write 需要读完同一版本全部内容,部分读取被拒
    w_partial = json.loads(await reg.execute("write", {"path": "doc.txt", "content": "all\n"}))
    assert "PARTIAL_READ" in w_partial["error"]

    # 外部只改了第 4 行(片段外),对第 1 行的 edit 也必须检测到 FILE_CHANGED
    (tmp_path / "doc.txt").write_bytes(b"l1\nl2\nl3\nl4-changed\n")
    e_stale = json.loads(await reg.execute("edit", {"path": "doc.txt", "old_text": "l1", "new_text": "L1"}))
    assert "FILE_CHANGED" in e_stale["error"]

    # 重新全读后,若磁盘仅把 LF 换成 CRLF,仍必须检测为 FILE_CHANGED
    assert "result" in json.loads(await reg.execute("read", {"path": "doc.txt"}))
    (tmp_path / "doc.txt").write_bytes(b"l1\r\nl2\r\nl3\r\nl4-changed\r\n")
    w_crlf = json.loads(await reg.execute("write", {"path": "doc.txt", "content": "x\n"}))
    assert "FILE_CHANGED" in w_crlf["error"]


# 场景 5:分段读齐同一版本后允许 write;读后文件被删报 FILE_DELETED,显式 read 确认不存在后才允许重建
async def test_segmented_full_read_and_delete_then_recreate(tmp_path):
    (tmp_path / "seg.txt").write_text("a\nb\nc\nd\n", encoding="utf-8")
    redis = FakeAsyncRedis()
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    reg = _reg(ws, redis)

    assert "result" in json.loads(await reg.execute("read", {"path": "seg.txt", "offset": 1, "limit": 2}))
    assert "result" in json.loads(await reg.execute("read", {"path": "seg.txt", "offset": 3, "limit": 2}))
    # 两段已覆盖全部 4 行,write 放行
    assert "result" in json.loads(await reg.execute("write", {"path": "seg.txt", "content": "v2\n"}))

    # 文件被外部删除后,直接 write 报 FILE_DELETED
    (tmp_path / "seg.txt").unlink()
    w_del = json.loads(await reg.execute("write", {"path": "seg.txt", "content": "recreated\n"}))
    assert "FILE_DELETED" in w_del["error"]
    assert not (tmp_path / "seg.txt").exists()

    # 显式 read 确认文件不存在后,允许重新 write 创建
    r_missing = json.loads(await reg.execute("read", {"path": "seg.txt"}))
    assert "error" in r_missing
    w_ok = json.loads(await reg.execute("write", {"path": "seg.txt", "content": "recreated\n"}))
    assert "result" in w_ok
    assert (tmp_path / "seg.txt").read_text(encoding="utf-8") == "recreated\n"


# 场景 6:读到不等于模型已看到 —— 同一轮模型工具批里同时发 read 和 write,write 不得借用本批 read 的新版
async def test_same_batch_read_does_not_authorize_write_in_same_turn(tmp_path):
    (tmp_path / "race.txt").write_text("v1\n", encoding="utf-8")
    redis = FakeAsyncRedis()
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    reg = _reg(ws, redis)

    class ScriptedLLM:
        def __init__(self):
            self.turn = 0

        async def stream(self, messages, tools):
            self.turn += 1
            if self.turn == 1:
                # 轮 1:先读 V1
                yield ToolCallDelta(0, "c_r1", "read", '{"path": "race.txt"}')
                yield Finish("tool_calls")
            elif self.turn == 2:
                # 外部把文件改成了 V2;但模型在没看到 V2 的前提下,同一批发出 read + write
                (tmp_path / "race.txt").write_text("v2-from-B\n", encoding="utf-8")
                yield ToolCallDelta(0, "c_r2", "read", '{"path": "race.txt"}')
                yield ToolCallDelta(1, "c_w2", "write", '{"path": "race.txt", "content": "stale-from-A\\n"}')
                yield Finish("tool_calls")
            elif self.turn == 3:
                # 轮 3:模型已看到轮 2 的 read 结果(V2),现在决定写 V3 应该放行
                yield ToolCallDelta(0, "c_w3", "write", '{"path": "race.txt", "content": "merged-v3\\n"}')
                yield Finish("tool_calls")
            else:
                yield TextDelta("done")
                yield Finish("stop")

    messages = [{"role": "user", "content": "edit"}]
    events = [ev async for ev in agent_loop(messages, ScriptedLLM(), reg)]
    tool_msgs = [m for m in messages if m["role"] == "tool"]
    by_id = {m["tool_call_id"]: json.loads(m["content"]) for m in tool_msgs}
    # 轮 2 的 write 虽然排在同批 read 后面,仍因未看到 V2 而被 FILE_CHANGED 拒绝
    assert "FILE_CHANGED" in by_id["c_w2"]["error"]
    # 轮 3 看到 V2 后再写成功
    assert "result" in by_id["c_w3"]
    assert (tmp_path / "race.txt").read_text(encoding="utf-8") == "merged-v3\n"
    assert events[-1].__class__.__name__ == "DoneEvent"


# 场景 7:Redis 分布式锁不可用时 fail-closed 拒绝写,不静默降级覆盖
async def test_redis_lock_failure_fails_closed(tmp_path):
    (tmp_path / "x.txt").write_text("keep\n", encoding="utf-8")

    class BrokenRedis:
        def lock(self, *args, **kwargs):
            raise RedisError("redis down")

    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    reg = _reg(ws, BrokenRedis())
    assert "result" in json.loads(await reg.execute("read", {"path": "x.txt"}))
    w = json.loads(await reg.execute("write", {"path": "x.txt", "content": "clobber\n"}))
    assert "FILE_LOCK_UNAVAILABLE" in w["error"]
    assert (tmp_path / "x.txt").read_text(encoding="utf-8") == "keep\n"


# 场景 8:codemode 内部使用独立版本快照,脚本内 read/write 不替父模型刷新基线
async def test_codemode_uses_isolated_file_tracker_snapshot(tmp_path):
    (tmp_path / "cm.txt").write_text("v1\n", encoding="utf-8")
    redis = FakeAsyncRedis()
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    reg = _reg(ws, redis)

    # 脚本内先 read 再 write 成功(脚本自己推进到 V2),但父执行者从未 read 过 cm.txt
    code = (
        'await tools.read(path="cm.txt")\n'
        'await tools.write(path="cm.txt", content="v2\\n")\n'
        'return "ok"'
    )
    out = json.loads(await reg.execute("codemode", {"code": code}))["result"]
    assert out["status"] == "completed"
    assert (tmp_path / "cm.txt").read_text(encoding="utf-8") == "v2\n"

    # 父执行者直接 write 仍须先 read(codemode 没有替父模型刷新基线)
    w_parent = json.loads(await reg.execute("write", {"path": "cm.txt", "content": "v3\n"}))
    assert "READ_REQUIRED" in w_parent["error"]


# 场景 9:Local 模式下符号链接别名指向同一真实文件,共享同一目标锁与版本基线
async def test_local_symlink_shares_canonical_target(tmp_path):
    real_file = tmp_path / "real.txt"
    real_file.write_text("v1\n", encoding="utf-8")
    link_file = tmp_path / "alias.txt"
    link_file.symlink_to(real_file)

    redis = FakeAsyncRedis()
    ws = LocalWorkspace(str(tmp_path))
    reg_a = _reg(ws, redis)
    reg_b = _reg(ws, redis)

    assert "result" in json.loads(await reg_a.execute("read", {"path": "real.txt"}))
    assert "result" in json.loads(await reg_b.execute("read", {"path": "alias.txt"}))

    # A 通过 real.txt 写入 V2
    assert "result" in json.loads(await reg_a.execute("write", {"path": "real.txt", "content": "v2\n"}))
    # B 通过 alias.txt 写同一文件被 FILE_CHANGED 拦截
    res_b = json.loads(await reg_b.execute("write", {"path": "alias.txt", "content": "stale\n"}))
    assert "FILE_CHANGED" in res_b["error"]
    assert real_file.read_text(encoding="utf-8") == "v2\n"
