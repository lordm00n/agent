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


# 场景 1:Local 与 Sandbox 主 Run 均注册 sub_agent;子实例与 task_wakeup 均不注册,codemode 也不能代派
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

    # task_wakeup 禁止再派生 sub_agent,阻断唤醒→派生→唤醒循环
    wake_reg = build_registry(
        sbx,
        context=ExecutionContext(
            user_id="u1", agent_id="a1", session_id="s1", run_id="r2",
            mode="sandbox", trigger="task_wakeup", task_manager=tm, llm=llm,
        ),
    )
    assert "sub_agent" not in wake_reg._tools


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
            # 唤醒 Run 也没有 sub_agent,且历史里带有 task_result
            if "sub_agent" not in tool_names and any(m.get("subtype") == "task_result" for m in messages):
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
                            rows = await task_store.list_undelivered_subagent_results(s, sid_holder[0])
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


# 场景 4:GET /api/v1/tasks/{id}/subagent 与 /events 鉴权 404、只读详情重放与 task_terminal 收尾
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

            # 他人越权 404
            assert (await other_client.get(f"/api/v1/tasks/{sub.id}/subagent")).status_code == 404
            # 普通非 sub_agent 任务查子接口 404
            async with session_factory() as s:
                bash_t = await task_store.create_task(
                    s, session_id=sid, user_id=user.id, agent_id=agent.id,
                    origin_run_id=run_id, tool_call_id="cb", tool_name="bash", args={"command": "ls"},
                )
            assert (await client.get(f"/api/v1/tasks/{bash_t.id}/subagent")).status_code == 404

            # 本人查询只读详情:含 text_delta、tool_start、tool_end 且顺序递增
            detail = await client.get(f"/api/v1/tasks/{sub.id}/subagent?after_seq=0&limit=100")
            assert detail.status_code == 200
            d = detail.json()
            assert d["task"]["id"] == sub.id
            types = [e["type"] for e in d["events"]]
            assert "text_delta" in types and "tool_start" in types and "tool_end" in types
            assert [e["seq"] for e in d["events"]] == sorted(e["seq"] for e in d["events"])

            # 订阅 SSE 重放全部事件并以 task_terminal 正常收尾
            sse_resp = await client.get(f"/api/v1/tasks/{sub.id}/subagent/events?after_seq=0")
            assert sse_resp.status_code == 200
            frames = [
                json.loads(line[6:])
                for line in sse_resp.text.splitlines()
                if line.startswith("data: ")
            ]
            assert frames[-1]["type"] == "task_terminal"
            assert frames[-1]["status"] == "completed"
            assert frames[-1]["last_seq"] == d["next_seq"]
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
