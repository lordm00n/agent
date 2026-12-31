"""SubAgent 端到端运行时与协议测试:立即后台派发、深度与权限隔离、忙时注入、空闲唤醒、级联取消、只读详情与 SSE。"""

import asyncio
import json

import httpx
import pytest
from fakeredis import FakeAsyncRedis

from server.agent.loop import agent_loop
from server.agent.runner import RunManager
from server.agent.tasks import BackgroundTaskManager
from server.api.app import create_app
from server.auth.password import hash_password
from server.db import agents as agent_store
from server.db import messages as msg_store
from server.db import sessions as session_store
from server.db import tasks as task_store
from server.db import users as user_store
from server.llm.openai_client import Finish, TextDelta, ToolCallDelta
from server.liveness import InstanceLiveness
from server.local.workspace import LocalWorkspace
from server.sandbox.workspace import LocalWorkspaceBackend, SandboxWorkspace
from server.settings import Settings
from server.tools.builtin import build_registry
from server.tools.dispatcher import ExecutionContext


def _settings(tmp_path) -> Settings:
    return Settings(
        api_key="sk-test",
        base_url=None,
        model="gpt-4o-mini",
        workspace_root=str(tmp_path),
        database_url="sqlite+aiosqlite://",
        jwt_secret="test-secret",
        redis_url="redis://localhost:6379/0",
        token_ttl_secs=3600,
        sandbox_local_simulation=True,
        local_mode_enabled=True,
    )


async def _login_client(app, session_factory, username="u_sub"):
    async with session_factory() as s:
        user = await user_store.create_user(s, username, hash_password("password123"))
        agent = await agent_store.create_agent(s, name="代码助手")
    transport = httpx.ASGITransport(app=app)
    client = httpx.AsyncClient(transport=transport, base_url="http://test")
    resp = await client.post("/api/v1/auth/login", json={"username": username, "password": "password123"})
    assert resp.status_code == 200
    token = resp.json()["access_token"]
    client.headers["Authorization"] = f"Bearer {token}"
    return client, user, agent


# 场景 1:Local 与 Sandbox 主 Run 及 task_wakeup 均注册 sub_agent;子实例与 a2a 禁止,codemode 也不能代派
def test_subagent_registration_boundaries(tmp_path):
    tm = BackgroundTaskManager(None)
    llm = object()
    sbx = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    loc = LocalWorkspace(str(tmp_path))

    for ws in (sbx, loc):
        reg = build_registry(
            ws,
            context=ExecutionContext(
                user_id="u1", agent_id="a1", session_id="s1", run_id="r1",
                mode=ws.mode, trigger="user", task_manager=tm, llm=llm,
            ),
        )
        assert "sub_agent" in reg._tools
        # codemode 声明里不得包含 sub_agent
        assert "def sub_agent(" not in reg._tools["codemode"].description

    # 子实例禁止 sub_agent 与 a2a_call_agent
    child_reg = build_registry(
        sbx,
        context=ExecutionContext(
            user_id="u1", agent_id="a1", session_id="s1", run_id="r1",
            mode="sandbox", trigger="subagent", is_subagent=True,
            task_manager=None, llm=llm,
            orchestration_targets=[{"id": "a2", "name": "审查员", "skills": []}],
        ),
    )
    assert "sub_agent" not in child_reg._tools
    assert "a2a_call_agent" not in child_reg._tools

    # task_wakeup 允许追问与新建 sub_agent;a2a 仍禁止
    wake_reg = build_registry(
        sbx,
        context=ExecutionContext(
            user_id="u1", agent_id="a1", session_id="s1", run_id="r2",
            mode="sandbox", trigger="task_wakeup", task_manager=tm, llm=llm,
        ),
    )
    assert "sub_agent" in wake_reg._tools

    a2a_reg = build_registry(
        sbx,
        context=ExecutionContext(
            user_id="u1", agent_id="a1", session_id="s1", run_id="r3",
            mode="sandbox", trigger="a2a", task_manager=tm, llm=llm,
        ),
    )
    assert "sub_agent" not in a2a_reg._tools


# 场景 2:立即后台派发 + 忙时 before_request 中途注入 + 空闲 task_wakeup 唤醒 + 不建子会话
async def test_subagent_async_dispatch_busy_inject_and_idle_wakeup(session_factory, tmp_path):
    (tmp_path / "info.txt").write_text("hello world\n", encoding="utf-8")
    redis = FakeAsyncRedis()
    tm = BackgroundTaskManager(session_factory, instance_id="inst-1", redis_client=redis)

    gate_a_done = asyncio.Event()
    gate_b_release = asyncio.Event()
    parent_turn_seen_a = asyncio.Event()
    sub_prompts: list[list[dict]] = []

    class MultiRoleLLM:
        def __init__(self):
            self.parent_turn = 0

        async def stream(self, messages, tools):
            tool_names = {t["function"]["name"] for t in tools}
            # 子实例没有 sub_agent 工具
            if "sub_agent" not in tool_names and messages and messages[0]["role"] == "system" and "# 角色与边界（临时 SubAgent" in messages[0]["content"]:
                sub_prompts.append(list(messages))
                user_text = messages[-1]["content"]
                if "任务A" in user_text:
                    yield TextDelta("前端已完成 Esc 修改")
                    yield Finish("stop")
                    gate_a_done.set()
                    return
                if "任务B" in user_text:
                    yield TextDelta("正在运行测试…")
                    await gate_b_release.wait()
                    yield TextDelta("3 个用例全部通过")
                    yield Finish("stop")
                    return
            # 唤醒 Run 历史里带有任务 B 的 task_result
            if any(
                m.get("subtype") == "task_result" and "回归测试" in (m.get("content") or "")
                for m in messages
            ):
                yield TextDelta("收到回归测试结论，全部通过。")
                yield Finish("stop")
                return

            self.parent_turn += 1
            if self.parent_turn == 1:
                # 轮 1:同时派发 A 和 B
                yield ToolCallDelta(0, "c_sub_a", "sub_agent", json.dumps({"name": "前端开发", "task": "任务A:改搜索框"}, ensure_ascii=False))
                yield ToolCallDelta(1, "c_sub_b", "sub_agent", json.dumps({"name": "回归测试", "task": "任务B:跑测试"}, ensure_ascii=False))
                yield Finish("tool_calls")
            elif self.parent_turn == 2:
                # 等 A 完成后再发起下一次请求:在轮 2 之前若 A 尚未完成,先调个工具拖一个 turn 让 before_request 领取 A
                if not any(m.get("subtype") == "task_result" for m in messages):
                    await asyncio.wait_for(gate_a_done.wait(), timeout=5.0)
                    # 给 watcher 一点时间把 A 的终局写进 DB
                    for _ in range(50):
                        async with session_factory() as s:
                            rows = await task_store.list_undelivered_task_results(s, sid_holder[0])
                        if rows:
                            break
                        await asyncio.sleep(0.02)
                    yield ToolCallDelta(0, "c_noop_read", "read", '{"path": "AGENTS.md"}')
                    yield Finish("tool_calls")
                else:
                    parent_turn_seen_a.set()
                    yield TextDelta("已在本轮直接收到前端开发结果，测试还在运行。")
                    yield Finish("stop")
            else:
                assert any(m.get("subtype") == "task_result" for m in messages)
                parent_turn_seen_a.set()
                yield TextDelta("已在本轮直接收到前端开发结果，测试还在运行。")
                yield Finish("stop")

    sid_holder = [""]
    llm = MultiRoleLLM()
    rm = RunManager(
        session_factory=session_factory, llm=llm, workspace_root=str(tmp_path),
        settings=_settings(tmp_path), task_manager=tm, instance_id="inst-1", redis_client=redis,
    )
    try:
        async with session_factory() as s:
            user = await user_store.create_user(s, "u_async", hash_password("password123"))
            agent = await agent_store.create_agent(s, name="代码助手")

        sid, run1_id = await rm.start_run(user.id, agent.id, None, "帮我改 Esc 并跑测试")
        sid_holder[0] = sid
        run1_events = [ev async for _, ev in rm.subscribe(run1_id, 0)]
        assert parent_turn_seen_a.is_set()
        # 父 Run SSE 发出可重放的 TaskResultEvent(wakeup=False)
        assert any(ev.__class__.__name__ == "TaskResultEvent" and not ev.wakeup for ev in run1_events)

        # 不产生任何子 ChatSession
        async with session_factory() as s:
            all_sessions = await session_store.list_sessions(s, user.id)
        assert len(all_sessions) == 1

        # 放行 B -> 会话此时空闲,自动触发 task_wakeup run
        gate_b_release.set()
        for _ in range(100):
            async with session_factory() as s:
                runs = await session_store.list_runs(s, sid)
            if len(runs) == 2 and runs[-1].status == "completed":
                break
            await asyncio.sleep(0.03)
        assert len(runs) == 2
        assert runs[-1].trigger == "task_wakeup" and runs[-1].status == "completed"
        # 子模型看不到父历史消息 "帮我改 Esc 并跑测试"
        assert all("帮我改 Esc 并跑测试" not in json.dumps(p, ensure_ascii=False) for p in sub_prompts)
    finally:
        await rm.shutdown()
        await tm.shutdown()


# 场景 3:显式停止父 Run 级联取消本轮所有存活后台任务(含 sub_agent 与同轮 bash),不误停旧 Run 任务,返回 cascade_cancel 摘要
async def test_cancel_parent_run_cascades_all_current_run_tasks_and_reports_summary(session_factory, tmp_path):
    redis = FakeAsyncRedis()
    sub_started = asyncio.Event()
    sub_cancelled = asyncio.Event()
    parent_hold = asyncio.Event()

    class CascadeLLM:
        def __init__(self):
            self.turns = 0

        async def stream(self, messages, tools):
            if messages and messages[0]["role"] == "system" and "# 角色与边界（临时 SubAgent" in messages[0]["content"]:
                sub_started.set()
                try:
                    await asyncio.sleep(30)
                except asyncio.CancelledError:
                    sub_cancelled.set()
                    raise
                yield TextDelta("unreachable")
                yield Finish("stop")
                return

            self.turns += 1
            if self.turns == 1:
                yield ToolCallDelta(0, "c_sa", "sub_agent", json.dumps({"name": "前端开发", "task": "长任务"}, ensure_ascii=False))
                yield Finish("tool_calls")
            else:
                parent_hold.set()
                await asyncio.sleep(30)
                yield TextDelta("never")
                yield Finish("stop")

    app = create_app(llm=CascadeLLM(), settings=_settings(tmp_path), session_factory=session_factory, redis_client=redis)
    async with app.router.lifespan_context(app):
        client, user, agent = await _login_client(app, session_factory, username="u_cascade")
        try:
            # 先在旧 Run 1 造一个仍在跑的历史后台任务,验证取消 Run 2 不会误杀 Run 1 的任务
            async with session_factory() as s:
                sess, old_run = await session_store.create_session_and_run(
                    s, user_id=user.id, agent_id=agent.id, title="t", prompt="old",
                    initial_messages=[{"role": "user", "content": "old"}], owner_instance_id=app.state.instance_id,
                )
                await session_store.finish_run(s, old_run.id, "completed")
                old_bg = await task_store.create_task(
                    s, session_id=sess.id, user_id=user.id, agent_id=agent.id,
                    origin_run_id=old_run.id, tool_call_id="c_old", tool_name="bash",
                    args={"command": "sleep 60"}, owner_instance_id=app.state.instance_id,
                )

            # 启动 Run 2,派发 SubAgent 后父 Run 卡住等待取消
            sid, run2_id = await app.state.run_manager.start_run(user.id, agent.id, sess.id, "run2")
            await asyncio.wait_for(sub_started.wait(), timeout=5.0)
            await asyncio.wait_for(parent_hold.wait(), timeout=5.0)

            resp = await client.post(f"/api/v1/runs/{run2_id}/cancel")
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "cancelled"
            cc = body["cascade_cancel"]
            assert len(cc["cancelled"]) == 1
            assert cc["cancelled"][0]["tool_name"] == "sub_agent"
            assert cc["cancelled"][0]["label"] == "前端开发"
            assert cc["unstopped"] == []

            await asyncio.wait_for(sub_cancelled.wait(), timeout=3.0)
            async with session_factory() as s:
                sub_task = await task_store.get_task(s, cc["cancelled"][0]["id"])
                old_task = await task_store.get_task(s, old_bg.id)
            assert sub_task.status == "cancelled"
            assert sub_task.error == "cancelled with parent run"
            # 旧 Run 的后台任务不被误杀
            assert old_task.status == "running"
        finally:
            await client.aclose()


# 场景 4:GET /api/v1/tasks/{id}/subagent 返回统一 runs/messages 结构、经 /runs/{sub_run_id}/events 重放 SSE、并隔离普通会话写入口
async def test_subagent_detail_and_sse_endpoints_and_auth(session_factory, tmp_path):
    redis = FakeAsyncRedis()
    done_gate = asyncio.Event()

    class TwoStepSubLLM:
        def __init__(self):
            self.parent_turns = 0
            self.sub_turns = 0

        async def stream(self, messages, tools):
            is_sub = bool(messages and messages[0]["role"] == "system" and "# 角色与边界（临时 SubAgent" in messages[0]["content"])
            if is_sub:
                self.sub_turns += 1
                if self.sub_turns == 1:
                    yield TextDelta("第一步：创建笔记。")
                    yield ToolCallDelta(0, "sub_c1", "write", '{"path": "note.txt", "content": "ok"}')
                    yield Finish("tool_calls")
                else:
                    yield TextDelta("已完成笔记创建。")
                    yield Finish("stop")
                    done_gate.set()
                return
            self.parent_turns += 1
            if self.parent_turns == 1:
                yield ToolCallDelta(0, "c_sa", "sub_agent", json.dumps({"name": "调研助手", "task": "写个笔记"}, ensure_ascii=False))
                yield Finish("tool_calls")
            else:
                yield TextDelta("好的。")
                yield Finish("stop")

    app = create_app(llm=TwoStepSubLLM(), settings=_settings(tmp_path), session_factory=session_factory, redis_client=redis)
    async with app.router.lifespan_context(app):
        client, user, agent = await _login_client(app, session_factory, username="u_sse")
        other_client, _, _ = await _login_client(app, session_factory, username="u_other")
        try:
            sid, run_id = await app.state.run_manager.start_run(user.id, agent.id, None, "派个子任务")
            [ev async for _, ev in app.state.run_manager.subscribe(run_id, 0)]
            await asyncio.wait_for(done_gate.wait(), timeout=5.0)
            await app.state.task_manager.wait_all_idle(timeout=5.0)

            async with session_factory() as s:
                tasks = await task_store.list_session_tasks(s, sid)
            sub = tasks[0]
            assert sub.status == "completed"
            subagent_id = sub.meta["subagent_id"]
            sub_run_id = sub.meta["subagent_run_id"]

            # 他人越权 404
            assert (await other_client.get(f"/api/v1/tasks/{sub.id}/subagent")).status_code == 404
            # 普通非 sub_agent 任务查子接口 404
            async with session_factory() as s:
                bash_t = await task_store.create_task(
                    s, session_id=sid, user_id=user.id, agent_id=agent.id,
                    origin_run_id=run_id, tool_call_id="cb", tool_name="bash", args={"command": "ls"},
                )
            assert (await client.get(f"/api/v1/tasks/{bash_t.id}/subagent")).status_code == 404

            # 本人查询只读详情:含 subagent_id、name、task、runs(含 messages)与 active_run_id
            detail = await client.get(f"/api/v1/tasks/{sub.id}/subagent")
            assert detail.status_code == 200
            d = detail.json()
            assert d["subagent_id"] == subagent_id
            assert d["name"] == "调研助手"
            assert d["task"]["id"] == sub.id
            assert d["active_run_id"] is None
            assert len(d["runs"]) == 1
            roles = [m["role"] for m in d["runs"][0]["messages"]]
            assert roles == ["user", "assistant", "tool", "assistant"]

            # 复用 /api/v1/runs/{sub_run_id}/events 重放子 Run 事件并以 done 正常收尾
            sse_resp = await client.get(f"/api/v1/runs/{sub_run_id}/events?after_seq=0")
            assert sse_resp.status_code == 200
            frames = [
                json.loads(line[6:])
                for line in sse_resp.text.splitlines()
                if line.startswith("data: ")
            ]
            assert any(f["type"] == "text_delta" for f in frames)
            assert any(f["type"] == "tool_start" and f["name"] == "write" for f in frames)
            assert frames[-1]["type"] == "done"

            # 普通会话列表不暴露隐藏子会话;直接访问子会话详情/发消息/取消子 run/删子会话均被 404 隔离
            sessions_resp = await client.get("/api/v1/sessions")
            assert [item["id"] for item in sessions_resp.json()] == [sid]
            assert (await client.get(f"/api/v1/sessions/{subagent_id}")).status_code == 404
            assert (
                await client.post(
                    f"/api/v1/agents/{agent.id}/runs",
                    json={"session_id": subagent_id, "content": "绕过主 Agent 说话"},
                )
            ).status_code == 404
            assert (await client.post(f"/api/v1/runs/{sub_run_id}/cancel")).status_code == 404
            assert (await client.delete(f"/api/v1/sessions/{subagent_id}")).status_code == 404
        finally:
            await client.aclose()
            await other_client.aclose()


# 场景 5:子任务超过 max_turns=20 仅该子任务 failed,不触发父 Run 熔断;默认主 loop max_turns=30
async def test_max_turns_defaults_30_for_parent_and_20_for_subagent(session_factory, tmp_path):
    import inspect
    from server.agent.subagent import SUBAGENT_MAX_TURNS

    assert inspect.signature(agent_loop).parameters["max_turns"].default == 30
    assert SUBAGENT_MAX_TURNS == 20


# 场景 6:InstanceLiveness 巡检补漏唤醒 —— 终局已落库但未触发唤醒时,巡检自动唤醒空闲会话
async def test_liveness_compensates_missed_subagent_wakeup(session_factory, tmp_path):
    redis = FakeAsyncRedis()
    woken: list[str] = []

    async def fake_wakeup(sid: str):
        woken.append(sid)
        return "wake-run-1"

    async with session_factory() as s:
        user = await user_store.create_user(s, "u_comp", hash_password("password123"))
        agent = await agent_store.create_agent(s, name="bot")
        sess, run = await session_store.create_session_and_run(
            s, user_id=user.id, agent_id=agent.id, title="t", prompt="p",
            initial_messages=[{"role": "user", "content": "p"}], owner_instance_id="inst-1",
        )
        await session_store.finish_run(s, run.id, "completed")
        t = await task_store.create_task(
            s, session_id=sess.id, user_id=user.id, agent_id=agent.id,
            origin_run_id=run.id, tool_call_id="c1", tool_name="sub_agent",
            args={"name": "A", "task": "t"}, meta={"subagent_id": "x"},
        )
        await task_store.finish_task(s, t.id, status="completed", result='{"subagent_id":"x","output":"ok"}')

    liveness = InstanceLiveness(
        session_factory=session_factory,
        redis_client=redis,
        instance_id="inst-1",
        wakeup_fn=fake_wakeup,
    )
    await liveness.beat_once()
    await liveness.reap_once()
    assert woken == [sess.id]


# 场景 7:显式停止父 Run 同时级联取消同轮已转后台的普通 bash 任务;部分任务无法确认停止时写入 unstopped 明细
async def test_cancel_parent_run_cascades_same_run_background_bash_and_reports_unstopped(session_factory, tmp_path, monkeypatch):
    from server.agent import runner as runner_mod
    from server.tools.dispatcher import Tool, ToolDispatcher
    from server.tools.registry import ToolRegistry

    redis = FakeAsyncRedis()
    bg_started = asyncio.Event()
    bg_cancelled = asyncio.Event()
    parent_hold = asyncio.Event()

    async def slow_bash(_args):
        bg_started.set()
        try:
            await asyncio.sleep(30)
            return {"exit_code": 0, "output": "done"}
        except asyncio.CancelledError:
            bg_cancelled.set()
            raise

    class BgParentLLM:
        def __init__(self):
            self.turn = 0

        async def stream(self, messages, tools):
            self.turn += 1
            if self.turn == 1:
                yield ToolCallDelta(0, "c_bash", "bash", '{"command": "sleep 30"}')
                yield Finish("tool_calls")
            else:
                parent_hold.set()
                await asyncio.sleep(30)
                yield TextDelta("never")
                yield Finish("stop")

    def fake_build_registry(_workspace, _catalog, ctx):
        disp = ToolDispatcher(ctx)
        disp.register(Tool(
            name="bash", description="bash", parameters={"type": "object", "properties": {"command": {"type": "string"}}},
            fn=slow_bash, execution_mode="sequential", backgroundable=True, background_timeout=0.05,
        ))
        return ToolRegistry(disp)

    monkeypatch.setattr(runner_mod, "build_registry", fake_build_registry)
    app = create_app(llm=BgParentLLM(), settings=_settings(tmp_path), session_factory=session_factory, redis_client=redis)
    async with app.router.lifespan_context(app):
        client, user, agent = await _login_client(app, session_factory, username="u_bash_cascade")
        try:
            sid, run_id = await app.state.run_manager.start_run(user.id, agent.id, None, "跑个长命令")
            await asyncio.wait_for(bg_started.wait(), timeout=3.0)
            await asyncio.wait_for(parent_hold.wait(), timeout=3.0)

            resp = await client.post(f"/api/v1/runs/{run_id}/cancel")
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "cancelled"
            cc = body["cascade_cancel"]
            assert len(cc["cancelled"]) == 1
            assert cc["cancelled"][0]["tool_name"] == "bash"
            assert cc["unstopped"] == []
            await asyncio.wait_for(bg_cancelled.wait(), timeout=2.0)

            # 另测部分无法确认停止:模拟一条属于另一失联/无响应属主的 running 任务,cancel_run_tasks 须归入 unstopped
            async with session_factory() as s:
                sess, run_u = await session_store.create_session_and_run(
                    s, user_id=user.id, agent_id=agent.id, title="t2", prompt="p",
                    initial_messages=[{"role": "user", "content": "p"}], owner_instance_id=app.state.instance_id,
                )
                await session_store.finish_run(s, run_u.id, "cancelled")
                ghost = await task_store.create_task(
                    s, session_id=sess.id, user_id=user.id, agent_id=agent.id,
                    origin_run_id=run_u.id, tool_call_id="c_ghost", tool_name="sub_agent",
                    args={"name": "远端任务", "task": "t"}, meta={"subagent_id": "g1"},
                    owner_instance_id="other-node",
                )
            monkeypatch.setattr("server.agent.tasks._CANCEL_TIMEOUT", 0.15)
            summary = await app.state.task_manager.cancel_run_tasks(sess.id, run_u.id)
            assert summary["cancelled"] == []
            assert len(summary["unstopped"]) == 1
            assert summary["unstopped"][0]["id"] == ghost.id
            assert summary["unstopped"][0]["label"] == "远端任务"
            assert summary["unstopped"][0]["reason"]
        finally:
            await client.aclose()


# 场景 8:单独终止 SubAgent 保留已完成步骤且不唤醒;子任务超 max_turns 仅自身 failed 不拖垮父 Run
async def test_single_cancel_subagent_silent_and_subagent_max_turns_isolated(session_factory, tmp_path, monkeypatch):
    from server.agent import subagent as subagent_mod

    monkeypatch.setattr(subagent_mod, "SUBAGENT_MAX_TURNS", 2)
    redis = FakeAsyncRedis()
    sub_entered_turn2 = asyncio.Event()

    class SubLoopLLM:
        def __init__(self):
            self.parent_turn = 0
            self.sub_turn_by_task: dict[str, int] = {}

        async def stream(self, messages, tools):
            is_sub = bool(messages and messages[0]["role"] == "system" and "# 角色与边界（临时 SubAgent" in messages[0]["content"])
            if is_sub:
                task_text = messages[1]["content"]
                if "无限循环" in task_text:
                    yield ToolCallDelta(0, "c_inf", "read", '{"path": "missing.txt"}')
                    yield Finish("tool_calls")
                    return
                if "可单停" in task_text:
                    yield TextDelta("已完成第一步分析。")
                    sub_entered_turn2.set()
                    await asyncio.sleep(30)
                    yield Finish("stop")
                    return
            self.parent_turn += 1
            if self.parent_turn == 1:
                yield ToolCallDelta(0, "c1", "sub_agent", json.dumps({"name": "失控子任务", "task": "无限循环"}, ensure_ascii=False))
                yield ToolCallDelta(1, "c2", "sub_agent", json.dumps({"name": "待停子任务", "task": "可单停"}, ensure_ascii=False))
                yield Finish("tool_calls")
            elif self.parent_turn == 2:
                yield TextDelta("两个子任务已派发。")
                yield Finish("stop")
            else:
                yield TextDelta("收到静默回执与失败报告。")
                yield Finish("stop")

    app = create_app(llm=SubLoopLLM(), settings=_settings(tmp_path), session_factory=session_factory, redis_client=redis)
    async with app.router.lifespan_context(app):
        client, user, agent = await _login_client(app, session_factory, username="u_iso")
        try:
            sid, run1_id = await app.state.run_manager.start_run(user.id, agent.id, None, "启动")
            [ev async for _, ev in app.state.run_manager.subscribe(run1_id, 0)]
            await asyncio.wait_for(sub_entered_turn2.wait(), timeout=3.0)

            async with session_factory() as s:
                tasks = await task_store.list_session_tasks(s, sid)
            by_name = {t.args["name"]: t for t in tasks}

            # 单独取消「待停子任务」
            c_resp = await client.post(f"/api/v1/tasks/{by_name['待停子任务'].id}/cancel")
            assert c_resp.status_code == 200 and c_resp.json()["status"] == "cancelled"

            # 等「失控子任务」因超 max_turns=2 自己 failed 并触发唤醒
            for _ in range(100):
                async with session_factory() as s:
                    t_inf = await task_store.get_task(s, by_name["失控子任务"].id)
                    runs = await session_store.list_runs(s, sid)
                if t_inf.status == "failed" and len(runs) >= 2 and runs[-1].status == "completed":
                    break
                await asyncio.sleep(0.03)
            assert t_inf.status == "failed"
            assert "max turns" in (t_inf.error or "")
            # 父 Run 1 仍是正常 completed,未被子任务超轮拖垮
            assert runs[0].status == "completed"
            # 被手动单停的子任务在唤醒时仍保持 notice_delivered=False(留给下次用户消息静默带入)
            async with session_factory() as s:
                t_c = await task_store.get_task(s, by_name["待停子任务"].id)
            assert t_c.status == "cancelled" and t_c.notice_delivered is False
        finally:
            await client.aclose()


# 场景 9:主 Agent(含 task_wakeup 轮)通过 subagent_id 追问已完成/已取消子任务,子模型看到完整历史且未闭合工具自动补占位
async def test_subagent_followup_in_wakeup_and_after_cancelled_repairs_history(session_factory, tmp_path):
    redis = FakeAsyncRedis()
    sub_received: list[list[dict]] = []
    wakeup_followup_done = asyncio.Event()

    class FollowupLLM:
        def __init__(self):
            self.parent_step = 0
            self.followup_sent = False

        async def stream(self, messages, tools):
            is_sub = bool(messages and messages[0]["role"] == "system" and "# 角色与边界（临时 SubAgent" in messages[0]["content"])
            if is_sub:
                sub_received.append(list(messages))
                last_user = messages[-1]["content"]
                if "第一轮任务" in last_user:
                    yield TextDelta("首轮结论：发现 2 个问题。")
                    yield Finish("stop")
                    return
                if "继续补充" in last_user:
                    # 追问时必须能看到首轮 user 与首轮 assistant 历史
                    assert any("第一轮任务" in (m.get("content") or "") for m in messages)
                    assert any("首轮结论：发现 2 个问题。" in (m.get("content") or "") for m in messages)
                    yield TextDelta("追问结论：已补充修复建议。")
                    yield Finish("stop")
                    wakeup_followup_done.set()
                    return
                if "从中断恢复" in last_user:
                    # 上一轮 cancelled 未闭合 tool_call 必须已被补上 role=tool 占位
                    assert any(m.get("role") == "tool" and m.get("tool_call_id") == "broken_tc" for m in messages)
                    yield TextDelta("已从中断处继续完成。")
                    yield Finish("stop")
                    return

            # 主 Agent:看最新 task_result 决定下一步
            tr_msgs = [m for m in messages if m.get("subtype") == "task_result"]
            if tr_msgs:
                payload = json.loads(tr_msgs[-1]["content"])
                last_item = payload["tasks"][-1]
                if "首轮结论" in (last_item.get("result") or "") and not self.followup_sent:
                    self.followup_sent = True
                    # 在 task_wakeup 轮里省略 name,仅传 subagent_id + task 发起追问
                    yield ToolCallDelta(
                        0, "c_fu", "sub_agent",
                        json.dumps({"subagent_id": last_item["subagent_id"], "task": "继续补充修复建议"}, ensure_ascii=False),
                    )
                    yield Finish("tool_calls")
                    return
                if "追问结论" in (last_item.get("result") or ""):
                    yield TextDelta("已拿到首轮和追问的全部结果。")
                    yield Finish("stop")
                    return
            self.parent_step += 1
            if self.parent_step == 1:
                yield ToolCallDelta(
                    0, "c_init", "sub_agent",
                    json.dumps({"name": "代码审查", "task": "第一轮任务：检查模块"}, ensure_ascii=False),
                )
                yield Finish("tool_calls")
            elif self.parent_step == 2:
                yield TextDelta("已派发代码审查。")
                yield Finish("stop")
            else:
                yield TextDelta("已发出追问，等待结果。")
                yield Finish("stop")

    app = create_app(llm=FollowupLLM(), settings=_settings(tmp_path), session_factory=session_factory, redis_client=redis)
    async with app.router.lifespan_context(app):
        client, user, agent = await _login_client(app, session_factory, username="u_followup")
        try:
            sid, run1_id = await app.state.run_manager.start_run(user.id, agent.id, None, "审查代码")
            [ev async for _, ev in app.state.run_manager.subscribe(run1_id, 0)]
            await asyncio.wait_for(wakeup_followup_done.wait(), timeout=5.0)
            # 等第 3 条 run(追问结果唤醒的汇总)结束
            for _ in range(120):
                async with session_factory() as s:
                    runs = await session_store.list_runs(s, sid)
                if len(runs) == 3 and runs[-1].status == "completed":
                    break
                await asyncio.sleep(0.03)
            assert len(runs) == 3
            assert runs[1].trigger == "task_wakeup" and runs[2].trigger == "task_wakeup"

            async with session_factory() as s:
                tasks = await task_store.list_session_tasks(s, sid)
            assert len(tasks) == 2
            t1, t2 = sorted(tasks, key=lambda r: r.meta["turn"])
            assert t1.id != t2.id
            assert t1.meta["subagent_id"] == t2.meta["subagent_id"]
            assert t1.meta["turn"] == 1 and t2.meta["turn"] == 2
            assert t2.args["name"] == "代码审查"

            # 详情接口用任意一轮 task_id(即使同秒创建)都稳定返回最新一轮 task 与完整 2 轮 runs + messages
            detail = await client.get(f"/api/v1/tasks/{t1.id}/subagent")
            assert detail.status_code == 200
            d = detail.json()
            assert d["subagent_id"] == t1.meta["subagent_id"]
            assert d["name"] == "代码审查"
            assert d["task"]["id"] == t2.id
            assert len(d["runs"]) == 2

            # 另造一轮 cancelled 且带未闭合 tool_call 的历史,验证追问时 repair_run_messages 自动补占位并跑通
            subagent_id = t1.meta["subagent_id"]
            async with session_factory() as s:
                sub_sess = await session_store.get_owned_session(s, user.id, subagent_id)
                broken_run = await session_store.create_run(
                    s, sub_sess, prompt="被取消轮",
                    initial_messages=[{"role": "user", "content": "被取消轮"}],
                    trigger="subagent", owner_instance_id=app.state.instance_id,
                )
                await msg_store.append_message(
                    s, subagent_id, broken_run.id,
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [{"id": "broken_tc", "type": "function", "function": {"name": "read", "arguments": '{"path":"a.py"}'}}],
                    },
                    owner_instance_id=app.state.instance_id,
                )
                await session_store.finish_run(s, broken_run.id, "cancelled")

                parent_sess = await session_store.get_owned_session(s, user.id, sid)
                p_run = await session_store.create_run(
                    s, parent_sess, prompt="继续",
                    initial_messages=[{"role": "user", "content": "继续"}],
                    owner_instance_id=app.state.instance_id,
                )
            t3_id, _ = await app.state.task_manager.launch_subagent(
                session_id=sid, user_id=user.id, agent_id=agent.id, origin_run_id=p_run.id,
                tool_call_id="tc_resume", name=None, task_prompt="从中断恢复并收尾",
                subagent_id=subagent_id, mode="sandbox",
                workspace=SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace"),
                sandbox_handle=None, llm=app.state.llm, agents_md_text="", catalog=None,
                settings=app.state.settings,
            )
            await app.state.task_manager.wait_all_idle(timeout=5.0)
            async with session_factory() as s:
                t3 = await task_store.get_task(s, t3_id)
                await session_store.finish_run(s, p_run.id, "completed")
            assert t3.status == "completed"
            assert "已从中断处继续完成" in (t3.result or "")
        finally:
            await client.aclose()


# 场景 10:SubAgent 上下文自动压缩落 compactions 表 + 同批并发追问同一 subagent_id 互斥(仅 1 成功 1 拒绝)
async def test_subagent_compaction_and_concurrent_followup_mutex(session_factory, tmp_path):
    from server.settings import CompactionProfile

    redis = FakeAsyncRedis()
    sub_release = asyncio.Event()
    summary_called = asyncio.Event()

    class CompactAndMutexLLM:
        def __init__(self):
            self.parent_turn = 0
            self.sub_calls = 0

        async def stream(self, messages, tools):
            # 摘要请求(compaction 直调,无 tools):只对 SubAgent 历史触发时置位
            if not tools and messages and "summarization assistant" in (messages[0].get("content") or ""):
                if "首轮长输出" in (messages[-1].get("content") or ""):
                    summary_called.set()
                yield TextDelta("## Goal\n完成子任务压缩测试\n## Progress\n### Done\n- [x] 首轮已完成")
                yield Finish("stop")
                return
            is_sub = bool(messages and messages[0]["role"] == "system" and "# 角色与边界（临时 SubAgent" in messages[0]["content"])
            if is_sub:
                self.sub_calls += 1
                if self.sub_calls == 1:
                    yield TextDelta("首轮长输出 " + ("A" * 400))
                    yield Finish("stop", total_tokens=500)
                    return
                await sub_release.wait()
                yield TextDelta("二轮追问完成。")
                yield Finish("stop", total_tokens=100)
                return

            self.parent_turn += 1
            if self.parent_turn == 1:
                yield ToolCallDelta(0, "c1", "sub_agent", json.dumps({"name": "分析员", "task": "首轮分析"}, ensure_ascii=False))
                yield Finish("tool_calls")
            elif self.parent_turn == 2:
                yield TextDelta("首轮已派发。")
                yield Finish("stop")
            else:
                tr_msgs = [m for m in messages if m.get("subtype") == "task_result"]
                if tr_msgs and self.parent_turn == 3:
                    sid_sub = json.loads(tr_msgs[-1]["content"])["tasks"][0]["subagent_id"]
                    # 同批并行对同一个 subagent_id 发起 2 次追问:只能成功 1 次,另 1 次工具返回 error
                    yield ToolCallDelta(
                        0, "c_f1", "sub_agent",
                        json.dumps({"subagent_id": sid_sub, "task": "并发追问一：请基于第一轮分析进一步补充边界条件和回归要点"}, ensure_ascii=False),
                    )
                    yield ToolCallDelta(
                        1, "c_f2", "sub_agent",
                        json.dumps({"subagent_id": sid_sub, "task": "并发追问二：请基于第一轮分析进一步补充边界条件和回归要点"}, ensure_ascii=False),
                    )
                    yield Finish("tool_calls")
                else:
                    yield TextDelta("并发测试收尾。")
                    yield Finish("stop")

    s_cfg = _settings(tmp_path)
    # 设小窗口让 SubAgent 第 2 轮触发 compaction
    s_cfg = Settings(**{
        **s_cfg.__dict__,
        "compaction_profile": CompactionProfile(context_window=300, reserve_tokens=50, keep_recent_tokens=20),
    })
    app = create_app(llm=CompactAndMutexLLM(), settings=s_cfg, session_factory=session_factory, redis_client=redis)
    assert isinstance(app.state.run_manager._compaction_profile, CompactionProfile)
    async with app.router.lifespan_context(app):
        _, user, agent = await _login_client(app, session_factory, username="u_comp_sub")
        sid, run1_id = await app.state.run_manager.start_run(user.id, agent.id, None, "开始")
        [ev async for _, ev in app.state.run_manager.subscribe(run1_id, 0)]

        # 等第 2 个 run(task_wakeup)发起并发追问并结束
        for _ in range(120):
            async with session_factory() as s:
                runs = await session_store.list_runs(s, sid)
            if len(runs) >= 2 and runs[1].status == "completed":
                break
            await asyncio.sleep(0.03)
        assert len(runs) >= 2 and runs[1].status == "completed"

        # 确认只有 1 个追问任务成功登记(总计 2 个任务:首轮 + 1 个追问),且另一条 tool 消息收到运行中报错
        async with session_factory() as s:
            tasks = await task_store.list_session_tasks(s, sid)
            parent_msgs = await msg_store.list_session_messages(s, sid)
        assert len(tasks) == 2
        tool_errors = [m.content for m in parent_msgs if m.role == "tool" and "仍在运行中" in (m.content or "")]
        assert len(tool_errors) == 1

        # 放行第 2 轮并验证 SubAgent 触发了 compaction 落 compactions 表
        sub_release.set()
        await asyncio.wait_for(summary_called.wait(), timeout=5.0)
        await app.state.task_manager.wait_all_idle(timeout=5.0)
        from server.db import compactions as comp_store
        async with session_factory() as s:
            comp = await comp_store.latest_compaction(s, tasks[0].meta["subagent_id"])
        assert comp is not None and "完成子任务压缩测试" in comp.summary


# 场景 11:build_registry(allowed_tools) 收窄工具与 codemode 声明,sub_agent 校验拒绝非法/越权 tools 与 skills
async def test_subagent_allowed_tools_and_skills_validation(tmp_path):
    from server.skills.loader import Skill, SkillCatalog

    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    catalog = SkillCatalog(skills=[Skill(name="pdf", description="read pdf", body="pdf body", root="/workspace/.agents/skills/pdf")])

    # allowed_tools 收窄工具集,同时联动 codemode 声明,且子实例即使传入 sub_agent/a2a_call_agent 也无法突破
    child_reg = build_registry(
        ws,
        catalog,
        context=ExecutionContext(
            user_id="u1", agent_id="a1", session_id="s1", run_id="r1",
            mode="sandbox", trigger="subagent", is_subagent=True,
            orchestration_targets=[{"id": "a2", "name": "B", "skills": []}],
        ),
        allowed_tools=["read", "codemode", "sub_agent", "a2a_call_agent"],
    )
    assert set(child_reg._tools.keys()) == {"read", "codemode"}
    cm_desc = child_reg._tools["codemode"].description
    assert "def read(" in cm_desc
    assert "def bash(" not in cm_desc
    assert "def write(" not in cm_desc

    # 主工具参数校验:非法工具名、禁止的 sub_agent、未知 skill、非数组/非字符串元素均返回 error
    tm = BackgroundTaskManager(None)
    parent_reg = build_registry(
        ws,
        catalog,
        context=ExecutionContext(
            user_id="u1", agent_id="a1", session_id="s1", run_id="r1",
            mode="sandbox", trigger="user", task_manager=tm, llm=object(),
            catalog=catalog, settings=_settings(tmp_path),
        ),
    )
    for bad_args, expected_substr in [
        ({"name": "A", "task": "t", "tools": "read"}, "must be of type array"),
        ({"name": "A", "task": "t", "tools": [123]}, "items must be of type string"),
        ({"name": "A", "task": "t", "tools": ["sub_agent"]}, "不支持工具"),
        ({"name": "A", "task": "t", "tools": ["web_search"]}, "不支持工具"),
        ({"name": "A", "task": "t", "skills": ["nonexistent"]}, "skill 不存在"),
    ]:
        res = json.loads(await parent_reg.execute("sub_agent", bad_args))
        assert "error" in res and expected_substr in res["error"]


# 场景 12:端到端软隔离 —— 指定 tools/skills 收窄子工具与提示词、动作刷新保留 meta、追问不传自动复用,未传时 meta 不写入对应字段,skills=[] 隐藏技能与 skill 工具
async def test_subagent_soft_isolation_runtime_and_followup_reuse(session_factory, tmp_path):
    from server.skills.loader import Skill, SkillCatalog

    (tmp_path / "a.txt").write_text("alpha\n", encoding="utf-8")
    redis = FakeAsyncRedis()
    tm = BackgroundTaskManager(session_factory, instance_id="inst-1", redis_client=redis)
    observed: list[dict] = []

    class ScopedSubLLM:
        def __init__(self):
            self.sub_read_done = False

        async def stream(self, messages, tools):
            tool_names = sorted(t["function"]["name"] for t in tools)
            sys_text = messages[0]["content"]
            last_user = messages[-1]["content"]
            observed.append({"task": last_user, "tools": tool_names, "sys": sys_text})
            # 首轮调用一次 read 触发 _update_action 写 meta,验证 tools/skills 不被覆盖丢失
            if "首轮带限制" in last_user and not self.sub_read_done:
                self.sub_read_done = True
                yield ToolCallDelta(0, "sub_r1", "read", '{"path": "a.txt"}')
                yield Finish("tool_calls")
                return
            yield TextDelta(f"完成：{last_user}")
            yield Finish("stop")

    catalog = SkillCatalog(skills=[
        Skill(name="alpha", description="alpha desc", body="alpha body", root="/workspace/.agents/skills/alpha"),
        Skill(name="beta", description="beta desc", body="beta body", root="/workspace/.agents/skills/beta"),
    ])
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    llm = ScopedSubLLM()
    rm = RunManager(
        session_factory=session_factory, llm=llm, workspace_root=str(tmp_path),
        settings=_settings(tmp_path), task_manager=tm, instance_id="inst-1", redis_client=redis,
    )
    try:
        async with session_factory() as s:
            user = await user_store.create_user(s, "u_scoped_rt", hash_password("password123"))
            agent = await agent_store.create_agent(s, name="主助手")
            sess, run = await session_store.create_session_and_run(
                s, user_id=user.id, agent_id=agent.id, title="t", prompt="go",
                initial_messages=[{"role": "user", "content": "go"}], owner_instance_id="inst-1",
            )

        parent_reg = build_registry(
            ws,
            catalog,
            context=ExecutionContext(
                user_id=user.id, agent_id=agent.id, session_id=sess.id, run_id=run.id,
                mode="sandbox", trigger="user", workspace=ws, task_manager=tm, llm=llm,
                catalog=catalog, settings=_settings(tmp_path), redis_client=redis,
            ),
        )
        r_scoped = json.loads(await parent_reg.execute(
            "sub_agent", {"name": "限权助手", "task": "首轮带限制", "tools": ["read"], "skills": ["alpha"]}
        ))
        r_plain = json.loads(await parent_reg.execute(
            "sub_agent", {"name": "全权助手", "task": "默认全继承"}
        ))
        r_read_only = json.loads(await parent_reg.execute(
            "sub_agent", {"name": "纯读无技能", "task": "只读测试", "tools": ["read"]}
        ))
        r_no_skills = json.loads(await parent_reg.execute(
            "sub_agent", {"name": "禁技能助手", "task": "禁用技能", "skills": []}
        ))
        await tm.wait_all_idle(timeout=5.0)

        # 首轮结束后检查 DB:配置落在子会话 sessions.meta(未传为 None),不写入 background_tasks.meta
        async with session_factory() as s:
            t_scoped = await task_store.get_task(s, r_scoped["task_id"])
            t_plain = await task_store.get_task(s, r_plain["task_id"])
            t_ro = await task_store.get_task(s, r_read_only["task_id"])
            t_ns = await task_store.get_task(s, r_no_skills["task_id"])
            s_scoped = await session_store.get_owned_session(s, user.id, r_scoped["subagent_id"])
            s_plain = await session_store.get_owned_session(s, user.id, r_plain["subagent_id"])
            s_ro = await session_store.get_owned_session(s, user.id, r_read_only["subagent_id"])
            s_ns = await session_store.get_owned_session(s, user.id, r_no_skills["subagent_id"])
        assert t_scoped.status == "completed"
        assert t_scoped.meta["last_action"] == "正在读取 a.txt"
        assert "tools" not in t_scoped.meta and "skills" not in t_scoped.meta
        assert s_scoped.meta == {"tools": ["read"], "skills": ["alpha"]}
        assert s_plain.meta is None
        assert s_ro.meta == {"tools": ["read"]}
        assert s_ns.meta == {"skills": []}

        # 对「限权助手」不传 tools/skills 发起追问:自动复用子会话 sessions.meta 里的 tools=["read"], skills=["alpha"]
        r_fu = json.loads(await parent_reg.execute(
            "sub_agent", {"subagent_id": r_scoped["subagent_id"], "task": "追问复用限制"}
        ))
        await tm.wait_all_idle(timeout=5.0)
        async with session_factory() as s:
            t_fu = await task_store.get_task(s, r_fu["task_id"])
            s_scoped_after = await session_store.get_owned_session(s, user.id, r_scoped["subagent_id"])
            await session_store.finish_run(s, run.id, "completed")
        assert t_fu.status == "completed"
        assert "tools" not in t_fu.meta and "skills" not in t_fu.meta
        assert s_scoped_after.meta == {"tools": ["read"], "skills": ["alpha"]}

        # 核对各子模型实际收到的 tools 与 <skills> 提示词
        by_task = {item["task"]: item for item in observed}
        # 1) 限权助手首轮 & 追问:自动补齐 skill 工具以加载 alpha,不含 beta / bash / write
        for key in ("首轮带限制", "追问复用限制"):
            assert by_task[key]["tools"] == ["read", "skill"]
            assert "- alpha: alpha desc" in by_task[key]["sys"]
            assert "- beta: beta desc" not in by_task[key]["sys"]
        # 2) 默认全继承:含全部子工具及 alpha + beta
        assert {"read", "write", "edit", "bash", "skill", "codemode"} <= set(by_task["默认全继承"]["tools"])
        assert "web_fetch" not in set(by_task["默认全继承"]["tools"])
        assert "- alpha: alpha desc" in by_task["默认全继承"]["sys"]
        assert "- beta: beta desc" in by_task["默认全继承"]["sys"]
        # 3) 只传 tools=["read"] 未传 skills:仅 read,且不注入 <skills> 段落
        assert by_task["只读测试"]["tools"] == ["read"]
        assert "<skills>" not in by_task["只读测试"]["sys"]
        # 4) 仅传 skills=[]:禁用 skill 工具且不注入 <skills> 段落,其余子工具保留
        assert "skill" not in by_task["禁用技能"]["tools"]
        assert {"read", "write", "edit", "bash", "codemode"} <= set(by_task["禁用技能"]["tools"])
        assert "<skills>" not in by_task["禁用技能"]["sys"]
    finally:
        await rm.shutdown()
        await tm.shutdown()

