"""A2A 编排工具端到端测试:仅 Sandbox 注入、首帧 tool_meta 实时透传、转后台落库 meta 与自动唤醒、手动取消联动 tasks/cancel、白名单与深度防环。"""

import asyncio
import json

import httpx
import pytest

from server.agent.events import ToolEndEvent, ToolMetaEvent, ToolStartEvent
from server.api.app import create_app
from server.auth.password import hash_password
from server.db import agents as agent_store
from server.db import sessions as session_store
from server.db import tasks as task_store
from server.db import users as user_store
from server.llm.openai_client import Finish, TextDelta, ToolCallDelta
from server.sandbox.workspace import LocalWorkspaceBackend, SandboxWorkspace
from server.settings import Settings
from server.storage.local import LocalObjectStorage
from server.tools.builtin import build_registry
from server.tools.dispatcher import ExecutionContext


class _StreamingASGIStream(httpx.AsyncByteStream):
    """逐块透传 ASGI http.response.body,让测试里真正按 SSE 帧实时接收(避免 ASGITransport 缓冲至流结束)。"""

    def __init__(self, queue: asyncio.Queue, task: asyncio.Task):
        self._queue = queue
        self._task = task

    async def __aiter__(self):
        while True:
            chunk = await self._queue.get()
            if chunk is None:
                return
            if isinstance(chunk, BaseException):
                raise chunk
            yield chunk

    async def aclose(self) -> None:
        if not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)


class StreamingASGITransport(httpx.AsyncBaseTransport):
    """面向 FastAPI ASGI app 的真流式测试传输层,保留完整 HTTP/SSE/鉴权/路由链路。"""

    def __init__(self, app):
        self._app = app

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        req_sent = False
        disconnect = asyncio.Event()
        started = asyncio.Event()
        status_holder: dict = {"status": 500, "headers": []}
        queue: asyncio.Queue = asyncio.Queue()

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": request.method,
            "scheme": request.url.scheme,
            "path": request.url.path,
            "raw_path": request.url.raw_path.split(b"?")[0],
            "query_string": request.url.query,
            "headers": [(k.lower(), v) for k, v in request.headers.raw],
            "server": (request.url.host, request.url.port or 80),
            "client": ("127.0.0.1", 0),
            "root_path": "",
        }

        async def receive():
            nonlocal req_sent
            if not req_sent:
                req_sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send(message):
            if message["type"] == "http.response.start":
                status_holder["status"] = message["status"]
                status_holder["headers"] = message.get("headers", [])
                started.set()
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                if chunk:
                    await queue.put(chunk)
                if not message.get("more_body", False):
                    await queue.put(None)

        async def run_app():
            try:
                await self._app(scope, receive, send)
            except BaseException as exc:
                if not started.is_set():
                    started.set()
                await queue.put(exc)
            finally:
                await queue.put(None)

        task = asyncio.create_task(run_app())
        await started.wait()
        return httpx.Response(
            status_code=status_holder["status"],
            headers=status_holder["headers"],
            stream=_StreamingASGIStream(queue, task),
            request=request,
        )


def _settings(tmp_path, *, max_depth: int = 3) -> Settings:
    return Settings(
        api_key="sk-test",
        base_url=None,
        model="test",
        workspace_root=str(tmp_path),
        database_url="sqlite+aiosqlite://",
        jwt_secret="test-secret-0123456789abcdef0123456789",
        redis_url="redis://localhost:6379/0",
        token_ttl_secs=7200,
        sandbox_local_simulation=True,
        local_mode_enabled=True,
        a2a_base_url="http://test",
        a2a_max_depth=max_depth,
    )


# 场景 1:注册隔离 —— 仅 sandbox 模式且配置了非空 orchestration_targets 才注入 a2a_call_agent;local 模式或空目标均不注入
def test_a2a_tool_registered_only_in_sandbox_with_targets(tmp_path):
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    targets = [{"id": "child-1", "name": "代码审查专家", "skills": [{"name": "audit", "description": "代码审计"}]}]
    settings = _settings(tmp_path)

    # sandbox + 有编排目标 → 注入 a2a_call_agent(parallel + backgroundable)
    reg_sbx = build_registry(
        ws,
        context=ExecutionContext(
            user_id="u1", agent_id="main-1", session_id="s1", run_id="r1",
            mode="sandbox", orchestration_targets=targets, settings=settings,
        ),
    )
    assert "a2a_call_agent" in reg_sbx.dispatcher.tools
    tool = reg_sbx.dispatcher.tools["a2a_call_agent"]
    assert tool.execution_mode == "parallel"
    assert tool.backgroundable is True

    # sandbox + 无编排目标 → 不注入
    reg_empty = build_registry(
        ws,
        context=ExecutionContext(
            user_id="u1", agent_id="main-1", session_id="s1", run_id="r1",
            mode="sandbox", orchestration_targets=[], settings=settings,
        ),
    )
    assert "a2a_call_agent" not in reg_empty.dispatcher.tools

    # local 模式即使带编排目标 → 绝不注入
    reg_local = build_registry(
        ws,
        context=ExecutionContext(
            user_id="u1", agent_id="main-1", session_id="s1", run_id="r1",
            mode="local", orchestration_targets=targets, settings=settings,
        ),
    )
    assert "a2a_call_agent" not in reg_local.dispatcher.tools


# 场景 2:完整编排主链路(快路径)—— 主 Agent 在 Sandbox 下调 a2a_call_agent,首帧即发 tool_meta(contextId),
# 完成后返回结构化 JSON,子会话带 trigger=a2a 与 parent_* 落库,系统提示词包含可编排清单
async def test_a2a_orchestrate_foreground_tool_meta_and_child_session(session_factory, tmp_path):
    settings = _settings(tmp_path)
    async with session_factory() as s:
        user = await user_store.create_user(s, "orch-u", hash_password("password123"))
        child = await agent_store.create_agent(s, name="代码审查专家")
        main = await agent_store.create_agent(s, name="通用助手")
        await agent_store.replace_orchestrations(s, main.id, [child.id])

    seen_prompts: list[list[dict]] = []

    class RoutingLLM:
        async def stream(self, messages, tools):
            seen_prompts.append(list(messages))
            tool_names = {t["function"]["name"] for t in tools}
            # 主 Agent 有 a2a_call_agent,子 Agent 无编排目标所以没有 a2a_call_agent
            if "a2a_call_agent" in tool_names:
                has_tool_result = any(m.get("role") == "tool" for m in messages)
                if not has_tool_result:
                    args = json.dumps({"target_agent_id": child.id, "task": "审查 loop.py 锁顺序"})
                    yield ToolCallDelta(0, "call_a2a_1", "a2a_call_agent", args)
                    yield Finish("tool_calls")
                else:
                    yield TextDelta("主 Agent 已汇总子 Agent 结论。")
                    yield Finish("stop")
            else:
                yield TextDelta("子 Agent 审计结论：锁顺序安全。")
                yield Finish("stop")

    app_holder: dict = {}

    def _client_factory():
        return httpx.AsyncClient(transport=StreamingASGITransport(app_holder["app"]), base_url="http://test")

    app = create_app(
        llm=RoutingLLM(),
        session_factory=session_factory,
        settings=settings,
        storage=LocalObjectStorage(tmp_path / "obj"),
        a2a_http_client_factory=_client_factory,
    )
    app_holder["app"] = app

    sid, rid = await app.state.run_manager.start_run(user.id, main.id, None, "帮我审计 loop.py")
    events = [ev async for _seq, ev in app.state.run_manager.subscribe(rid, 0)]

    # 主 Agent 的系统提示词应包含可编排目标清单
    system_msgs = [m["content"] for m in seen_prompts[0] if m.get("role") == "system"]
    assert system_msgs and child.id in system_msgs[0] and "代码审查专家" in system_msgs[0]

    # SSE 流中必须出现 ToolMetaEvent,携带 target_agent_id/target_agent_name/context_id/task_id
    meta_events = [e for e in events if isinstance(e, ToolMetaEvent)]
    assert len(meta_events) == 1
    meta = meta_events[0].meta
    assert meta_events[0].id == "call_a2a_1"
    assert meta["target_agent_id"] == child.id
    assert meta["target_agent_name"] == "代码审查专家"
    assert meta["context_id"] and meta["task_id"]

    # ToolEndEvent 结果为标准结构化 JSON
    end_events = [e for e in events if isinstance(e, ToolEndEvent)]
    assert len(end_events) == 1
    res = json.loads(end_events[0].result)["result"]
    assert res["status"] == "completed"
    assert res["context_id"] == meta["context_id"]
    assert res["task_id"] == meta["task_id"]
    assert "锁顺序安全" in res["output"]

    # 子会话落库校验
    async with session_factory() as s:
        child_sess = await session_store.get_owned_session(s, user.id, meta["context_id"])
    assert child_sess is not None
    assert child_sess.agent_id == child.id
    assert child_sess.trigger == "a2a"
    assert child_sess.parent_session_id == sid
    assert child_sess.parent_agent_id == main.id


# 场景 3:白名单限制 —— 传入未配置在 orchestration_targets 的 target_agent_id 时,工具优雅返回 error 而不发起请求
async def test_a2a_tool_rejects_unlisted_target_agent(session_factory, tmp_path):
    settings = _settings(tmp_path)
    ws = SandboxWorkspace(LocalWorkspaceBackend(tmp_path), root="/workspace")
    targets = [{"id": "allowed-1", "name": "允许目标", "skills": []}]
    reg = build_registry(
        ws,
        context=ExecutionContext(
            user_id="u1", agent_id="main-1", session_id="s1", run_id="r1",
            mode="sandbox", orchestration_targets=targets, settings=settings,
        ),
    )
    raw = await reg.execute("a2a_call_agent", {"target_agent_id": "forbidden-2", "task": "do something"})
    parsed = json.loads(raw)
    assert "error" in parsed and "forbidden-2" in parsed["error"]


# 场景 4:后台接管 + 自动唤醒 —— 长耗时子 Agent 超时转 BackgroundTask(落库 meta 含 context_id/task_id),
# 放行子 Agent 后主会话自动触发 task_wakeup run 汇总结果
async def test_a2a_orchestrate_background_adopt_meta_and_wakeup(session_factory, tmp_path, monkeypatch):
    from server.a2a import tool as a2a_tool_mod

    monkeypatch.setattr(a2a_tool_mod, "A2A_BACKGROUND_TIMEOUT", 0.08)
    settings = _settings(tmp_path)
    async with session_factory() as s:
        user = await user_store.create_user(s, "bg-orch", hash_password("password123"))
        child = await agent_store.create_agent(s, name="文档撰写助手")
        main = await agent_store.create_agent(s, name="通用助手")
        await agent_store.replace_orchestrations(s, main.id, [child.id])

    child_started = asyncio.Event()
    child_release = asyncio.Event()

    class SlowChildLLM:
        async def stream(self, messages, tools):
            tool_names = {t["function"]["name"] for t in tools}
            if "a2a_call_agent" in tool_names:
                if any(m.get("subtype") == "task_result" for m in messages):
                    yield TextDelta("已收到文档撰写助手后台产出并汇总。")
                    yield Finish("stop")
                elif any(m.get("role") == "tool" for m in messages):
                    yield TextDelta("已派发到后台执行。")
                    yield Finish("stop")
                else:
                    args = json.dumps({"target_agent_id": child.id, "task": "起草 A2A 接口变更说明"})
                    yield ToolCallDelta(0, "call_bg_a2a", "a2a_call_agent", args)
                    yield Finish("tool_calls")
            else:
                yield TextDelta("草稿前半段...")
                child_started.set()
                await child_release.wait()
                yield TextDelta("草稿完成。")
                yield Finish("stop")

    app_holder: dict = {}

    def _client_factory():
        return httpx.AsyncClient(transport=StreamingASGITransport(app_holder["app"]), base_url="http://test")

    app = create_app(
        llm=SlowChildLLM(),
        session_factory=session_factory,
        settings=settings,
        storage=LocalObjectStorage(tmp_path / "obj"),
        a2a_http_client_factory=_client_factory,
    )
    app_holder["app"] = app

    sid, rid = await app.state.run_manager.start_run(user.id, main.id, None, "帮我写接口变更说明")
    async for _seq, _ev in app.state.run_manager.subscribe(rid, 0):
        pass

    await asyncio.wait_for(child_started.wait(), timeout=2.0)

    # 后台任务已落库且 meta 带有子会话 context_id 与 task_id
    async with session_factory() as s:
        bg_tasks = await task_store.list_session_tasks(s, sid)
    assert len(bg_tasks) == 1
    bg = bg_tasks[0]
    assert bg.tool_name == "a2a_call_agent"
    assert bg.status == "running"
    assert bg.meta is not None
    assert bg.meta["target_agent_id"] == child.id
    assert bg.meta["target_agent_name"] == "文档撰写助手"
    assert bg.meta["context_id"] and bg.meta["task_id"]

    # 放行子 Agent → 后台任务 completed → 自动唤醒主 Agent
    child_release.set()
    for _ in range(150):
        async with session_factory() as s:
            runs = await session_store.list_runs(s, sid)
        if len(runs) == 2 and runs[-1].status == "completed":
            break
        await asyncio.sleep(0.02)
    assert len(runs) == 2
    assert runs[-1].trigger == "task_wakeup" and runs[-1].status == "completed"


# 场景 5:取消联动 —— 手动终止主会话的 a2a_call_agent 后台任务时,向子 Agent 端点发 tasks/cancel 同步停止子 run
async def test_a2a_cancel_background_task_cancels_child_run(session_factory, tmp_path, monkeypatch):
    from server.a2a import tool as a2a_tool_mod

    monkeypatch.setattr(a2a_tool_mod, "A2A_BACKGROUND_TIMEOUT", 0.08)
    settings = _settings(tmp_path)
    async with session_factory() as s:
        user = await user_store.create_user(s, "cancel-orch", hash_password("password123"))
        child = await agent_store.create_agent(s, name="性能分析专家")
        main = await agent_store.create_agent(s, name="通用助手")
        await agent_store.replace_orchestrations(s, main.id, [child.id])

    child_started = asyncio.Event()
    child_release = asyncio.Event()

    class EndlessChildLLM:
        async def stream(self, messages, tools):
            tool_names = {t["function"]["name"] for t in tools}
            if "a2a_call_agent" in tool_names:
                if any(m.get("role") == "tool" for m in messages):
                    yield TextDelta("压测已转后台。")
                    yield Finish("stop")
                else:
                    args = json.dumps({"target_agent_id": child.id, "task": "压测 SSE 并发"})
                    yield ToolCallDelta(0, "call_cancel_a2a", "a2a_call_agent", args)
                    yield Finish("tool_calls")
            else:
                yield TextDelta("开始压测...")
                child_started.set()
                await child_release.wait()
                yield Finish("stop")

    app_holder: dict = {}

    def _client_factory():
        return httpx.AsyncClient(transport=StreamingASGITransport(app_holder["app"]), base_url="http://test")

    app = create_app(
        llm=EndlessChildLLM(),
        session_factory=session_factory,
        settings=settings,
        storage=LocalObjectStorage(tmp_path / "obj"),
        a2a_http_client_factory=_client_factory,
    )
    app_holder["app"] = app

    sid, rid = await app.state.run_manager.start_run(user.id, main.id, None, "帮我压测")
    async for _seq, _ev in app.state.run_manager.subscribe(rid, 0):
        pass
    await asyncio.wait_for(child_started.wait(), timeout=2.0)

    async with session_factory() as s:
        bg = (await task_store.list_session_tasks(s, sid))[0]
    child_run_id = bg.meta["task_id"]

    # 手动取消主会话的后台任务
    cancelled = await app.state.task_manager.cancel_task(user.id, bg.id)
    assert cancelled.status == "cancelled"

    # 子 Agent 对应的 run 必须被 tasks/cancel 联动停止为 cancelled
    for _ in range(100):
        async with session_factory() as s:
            child_run = await session_store.get_run(s, child_run_id)
        if child_run is not None and child_run.status == "cancelled":
            break
        await asyncio.sleep(0.02)
    assert child_run is not None and child_run.status == "cancelled"


# 场景 6:子 Agent 启动慢于 5s(首帧 contextId 晚于 adopt 到达)→ update_meta 补写库并推送 task_updated 事件
async def test_a2a_late_meta_after_adopt_updates_db_and_emits_task_updated(session_factory):
    from server.agent.tasks import BackgroundTaskManager
    from server.tools.dispatcher import ExecutionContext, Tool, ToolDispatcher, current_tool_meta_cb

    tm = BackgroundTaskManager(session_factory)
    async with session_factory() as s:
        sess, run = await session_store.create_session_and_run(
            s, user_id="u1", agent_id="a1", title="t", prompt="q",
            initial_messages=[{"role": "user", "content": "q"}],
        )

    events: list[dict] = []

    async def _collect():
        async for ev in tm.subscribe_session(sess.id):
            events.append(ev)
            if ev["type"] == "task_finished":
                return

    collector = asyncio.create_task(_collect())
    await asyncio.sleep(0.01)

    allow_meta = asyncio.Event()
    allow_finish = asyncio.Event()

    async def slow_meta_tool(_args):
        await allow_meta.wait()
        cb = current_tool_meta_cb.get()
        assert cb is not None
        await cb({
            "target_agent_id": "a2",
            "target_agent_name": "安全扫描助手",
            "context_id": "child-late-1",
            "task_id": "run-late-1",
        })
        await allow_finish.wait()
        return {"status": "completed", "context_id": "child-late-1"}

    disp = ToolDispatcher(ExecutionContext(
        user_id="u1", agent_id="a1", session_id=sess.id, run_id=run.id, task_manager=tm,
    ))
    disp.register(Tool(
        name="a2a_call_agent", description="a2a", parameters={"type": "object"},
        fn=slow_meta_tool, execution_mode="parallel", backgroundable=True, background_timeout=0.04,
    ))
    outcome = await disp.dispatch("a2a_call_agent", {}, tool_call_id="call_late")
    assert outcome.backgrounded is True
    task_id = outcome.value["task_id"]

    # adopt 后才收到首帧 meta → 必须补写 background_tasks.meta 并推 task_updated
    allow_meta.set()
    await asyncio.sleep(0.05)
    async with session_factory() as s:
        row = await task_store.get_task(s, task_id)
    assert row is not None and row.meta["context_id"] == "child-late-1"

    allow_finish.set()
    await asyncio.wait_for(collector, timeout=2.0)
    await tm.wait_all_idle(timeout=2.0)
    assert [e["type"] for e in events] == ["task_started", "task_updated", "task_finished"]
    assert events[1]["task"]["meta"]["context_id"] == "child-late-1"


# 场景 7:子 Agent 执行失败时仍保留首帧 contextId(前景失败 JSON 带 meta 字段,前端卡片仍可点击查看报错子会话)
async def test_a2a_child_failure_preserves_context_id_in_error_meta(session_factory, tmp_path):
    settings = _settings(tmp_path)
    async with session_factory() as s:
        user = await user_store.create_user(s, "fail-orch", hash_password("password123"))
        child = await agent_store.create_agent(s, name="SQL 审计助手")
        main = await agent_store.create_agent(s, name="通用助手")
        await agent_store.replace_orchestrations(s, main.id, [child.id])

    class FailingChildLLM:
        async def stream(self, messages, tools):
            tool_names = {t["function"]["name"] for t in tools}
            if "a2a_call_agent" in tool_names:
                if any(m.get("role") == "tool" for m in messages):
                    yield TextDelta("子 Agent 失败了。")
                    yield Finish("stop")
                else:
                    args = json.dumps({"target_agent_id": child.id, "task": "校验索引"})
                    yield ToolCallDelta(0, "call_fail_a2a", "a2a_call_agent", args)
                    yield Finish("tool_calls")
            else:
                raise RuntimeError("sandbox timeout (503)")
                yield  # pragma: no cover

    app_holder: dict = {}

    def _client_factory():
        return httpx.AsyncClient(transport=StreamingASGITransport(app_holder["app"]), base_url="http://test")

    app = create_app(
        llm=FailingChildLLM(),
        session_factory=session_factory,
        settings=settings,
        storage=LocalObjectStorage(tmp_path / "obj"),
        a2a_http_client_factory=_client_factory,
    )
    app_holder["app"] = app

    _sid, rid = await app.state.run_manager.start_run(user.id, main.id, None, "审计 SQL")
    events = [ev async for _seq, ev in app.state.run_manager.subscribe(rid, 0)]
    end = [e for e in events if isinstance(e, ToolEndEvent)][0]
    parsed = json.loads(end.result)
    assert "error" in parsed and "503" in parsed["error"]
    assert parsed["meta"]["target_agent_id"] == child.id
    assert parsed["meta"]["context_id"] and parsed["meta"]["task_id"]

