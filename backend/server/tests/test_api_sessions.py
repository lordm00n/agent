"""api 层 sessions/runs 测试:新契约的响应头、状态码、越权与重订阅(spec §5)。"""

import asyncio
import json
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import create_async_engine

from server.api.app import create_app
from server.api.deps import get_current_user
from server.auth.jwt import issue_token
from server.auth.password import hash_password
from server.db import agents as agent_store
from server.db import sandboxes as sandbox_store
from server.db import sessions as store
from server.db import users as user_store
from server.db.base import init_db, make_session_factory
from server.llm.openai_client import Finish, TextDelta
from server.settings import Settings
from server.tests.helpers import auth_bypass


@pytest.fixture(autouse=True)
def _isolate_home(monkeypatch, tmp_path):
    """HOME 指向空目录,隔离 ~/.agents/skills,不受本机真实 skill 干扰。"""
    monkeypatch.setenv("HOME", str(tmp_path / "fake-home"))


class FakeLLM:
    """按脚本回放的假模型,记录每次收到的 messages。"""

    def __init__(self, turns):
        self._turns = list(turns)
        self.requests = []

    async def stream(self, messages, tools):
        self.requests.append(list(messages))
        for event in self._turns.pop(0):
            yield event


class GatedLLM:
    """先吐一个增量再挂起,等 gate 放行 —— 模拟长耗时生成。"""

    def __init__(self):
        self.gate = asyncio.Event()

    async def stream(self, messages, tools):
        yield TextDelta("a")
        await self.gate.wait()
        yield TextDelta("b")
        yield Finish(reason="stop")


def _settings(tmp_path) -> Settings:
    return Settings(
        api_key="sk-test", base_url=None, model="test", workspace_root=str(tmp_path),
        database_url="sqlite+aiosqlite://", jwt_secret="test-secret-0123456789abcdef0123456789",
        redis_url="redis://localhost:6379/0", token_ttl_secs=7200,
        sandbox_local_simulation=True, local_mode_enabled=True,
    )


async def _app(session_factory, llm, tmp_path):
    app = create_app(llm=llm, session_factory=session_factory, settings=_settings(tmp_path))
    user = await auth_bypass(app, session_factory)
    async with session_factory() as s:
        agent = await agent_store.create_agent(s, name="bot")
    return app, user, agent


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _parse_sse(text) -> list[dict]:
    return [
        json.loads(line.removeprefix("data: "))
        for line in text.splitlines()
        if line.startswith("data: ")
    ]


# 真实鉴权下首发和两种重订阅在流式阶段都不占 DB 连接,且反代不得缓存或缓冲。
async def test_sse_headers_and_connection_lifetime(session_factory, tmp_path, monkeypatch):
    settings = _settings(tmp_path)
    async with session_factory() as s:
        user = await user_store.create_user(s, "tester", "unused")
        sess, run = await store.create_session_and_run(
            s, user_id=user.id, agent_id="a", title="t", prompt="q",
            initial_messages=[{"role": "user", "content": "q"}],
        )
    redis = AsyncMock()
    redis.exists.return_value = 1
    app = create_app(settings=settings, session_factory=session_factory, llm=object(), redis_client=redis)
    pool = session_factory.kw["bind"].pool
    checked_out = []

    async def start(**kwargs):
        checked_out.append(pool.checkedout())
        return sess.id, run.id

    async def subscribe(*args):
        checked_out.append(pool.checkedout())
        return
        yield  # pragma: no cover - 模拟空事件流

    monkeypatch.setattr(app.state.run_manager, "start_run", start)
    monkeypatch.setattr(app.state.run_manager, "subscribe", subscribe)
    app.state.task_manager = SimpleNamespace(
        subscribe_session=subscribe, session_events=lambda sid: nullcontext(subscribe(sid)),
    )
    async with asyncio.timeout(2) as deadline, _client(app) as client:
        client.headers["Authorization"] = f"Bearer {issue_token(settings.jwt_secret, user.id, 60)}"
        responses = [
            await client.post("/api/v1/agents/a/runs", json={"content": "hi"}),
            await client.get(f"/api/v1/runs/{run.id}/events"),
            await client.get(f"/api/v1/sessions/{sess.id}/events"),
        ]
    assert not deadline.expired(), "start_run 立即返回时断线监听不应卡住响应"
    assert checked_out == [0, 0, 0, 0]
    for response in responses:
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert "no-cache" in response.headers["cache-control"]
        assert "no-store" in response.headers["cache-control"]
        assert response.headers["x-accel-buffering"] == "no"


# 首发:200 SSE,响应头带 X-Session-Id/X-Run-Id,事件带 seq,done 瘦身不含 messages
async def test_start_run_headers_and_slim_done(session_factory, tmp_path):
    app, _user, agent = await _app(session_factory, FakeLLM([[TextDelta("hi"), Finish(reason="stop")]]), tmp_path)
    async with _client(app) as client:
        resp = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "hello world foo"})
        assert resp.status_code == 200
        session_id, run_id = resp.headers["x-session-id"], resp.headers["x-run-id"]
        assert session_id and run_id
        events = _parse_sse(resp.text)
        assert [e["seq"] for e in events] == [1, 2]
        assert events[0] == {"type": "text_delta", "seq": 1, "content": "hi"}
        assert events[-1] == {"type": "done", "seq": 2, "status": "completed"}
        detail = (await client.get(f"/api/v1/sessions/{session_id}")).json()
    assert detail["title"] == "hello worl"
    assert detail["runs"][0]["id"] == run_id
    assert detail["runs"][0]["messages"] == [
        {"role": "user", "content": "hello world foo"},
        {"role": "assistant", "content": "hi"},
    ]


# 空白 content 与缺字段:422(还没碰 LLM)
async def test_start_run_blank_content_422(session_factory, tmp_path):
    app, _user, agent = await _app(session_factory, FakeLLM([]), tmp_path)
    async with _client(app) as client:
        assert (await client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "   "})).status_code == 422
        assert (await client.post(f"/api/v1/agents/{agent.id}/runs", json={})).status_code == 422


# agent 不存在 404;session 与路径 agent 不一致 404
async def test_start_run_not_found_cases(session_factory, tmp_path):
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")]])
    app, _user, agent = await _app(session_factory, llm, tmp_path)
    async with _client(app) as client:
        assert (await client.post("/api/v1/agents/nope/runs", json={"content": "q"})).status_code == 404
        resp = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "q"})
        session_id = resp.headers["x-session-id"]
        async with session_factory() as s:
            other = await agent_store.create_agent(s, name="other")
        mismatched = await client.post(
            f"/api/v1/agents/{other.id}/runs", json={"session_id": session_id, "content": "q2"}
        )
        assert mismatched.status_code == 404


@pytest.mark.parametrize(("race", "status", "action"), [("busy", 409, "retry"), ("deleted", 404, "new session")])
# 工作区准备完成后被别的实例抢先启动或删除,返回可恢复提示,不启动第二次模型请求
async def test_session_changes_after_precheck(session_factory, tmp_path, monkeypatch, race, status, action):
    llm = FakeLLM([])
    app, user, agent = await _app(session_factory, llm, tmp_path)
    async with session_factory() as s:
        sess, run = await store.create_session_and_run(s, user.id, agent.id, "t", "q", [])
        await store.finish_run(s, run.id, "completed")
    manager = app.state.run_manager
    prepare = manager._prepare_workspace

    async def race_after_prepare(*args, **kwargs):
        result = await prepare(*args, **kwargs)
        async with session_factory() as s:
            if race == "busy":
                await store.create_run(s, sess, "other", [])
            else:
                await store.delete_session(s, user.id, sess.id)
        return result

    monkeypatch.setattr(manager, "_prepare_workspace", race_after_prepare)
    async with _client(app) as client:
        resp = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"session_id": sess.id, "content": "late"})
    assert resp.status_code == status
    assert action in resp.json()["detail"].lower()
    assert not llm.requests


@pytest.mark.parametrize("action", ["start", "delete", "delete_recheck"])
# 验租前的行锁或删除前的 running 复核遇到超时,应返回可重试冲突而非 500
async def test_initial_session_lock_timeout(session_factory, tmp_path, action):
    from sqlalchemy import event
    from sqlalchemy.orm import Session

    app, user, agent = await _app(session_factory, FakeLLM([]), tmp_path)
    async with session_factory() as s:
        sess, run = await store.create_session_and_run(s, user.id, agent.id, "t", "q", [])
        await store.finish_run(s, run.id, "completed")

    def timeout(execution):
        sql = str(execution.statement)
        target = "runs" if action == "delete_recheck" else "sessions"
        if sql.startswith(f"UPDATE {target}") or (f"FROM {target}" in sql and "FOR UPDATE" in sql):
            raise OperationalError("lock", {}, Exception(1205, "lock wait timeout"))

    event.listen(Session, "do_orm_execute", timeout)
    try:
        async with _client(app) as client:
            if action == "start":
                resp = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"session_id": sess.id, "content": "next"})
            else:
                resp = await client.delete(f"/api/v1/sessions/{sess.id}")
    finally:
        event.remove(Session, "do_orm_execute", timeout)
    assert resp.status_code == 409 and "retry" in resp.json()["detail"]


# 删除会话事务遇到锁等待超时,响应提示可重试,历史仍在
async def test_delete_session_lock_timeout(session_factory, tmp_path, monkeypatch):
    app, user, agent = await _app(session_factory, FakeLLM([]), tmp_path)
    async with session_factory() as s:
        sess, run = await store.create_session_and_run(s, user.id, agent.id, "t", "q", [])
        await store.finish_run(s, run.id, "completed")

    async def timeout(*args):
        raise OperationalError("delete", {}, Exception(1205, "lock wait timeout"))

    monkeypatch.setattr(sandbox_store, "delete_session_records", timeout)
    async with _client(app) as client:
        resp = await client.delete(f"/api/v1/sessions/{sess.id}")
        assert resp.status_code == 409 and "retry" in resp.json()["detail"]
        assert (await client.get(f"/api/v1/sessions/{sess.id}")).status_code == 200


# 同 session 已有 running 时再发 → 409;cancel 后 run 落 cancelled 且幂等
# 注意:ASGITransport 会跑完整个 ASGI app 才返回,长流不能用 client.stream 同步等响应头,
# 首个 run 挂后台任务,靠轮询列表摘要拿 session/run id,cancel 让流结束后后台任务才返回。
async def test_conflict_409_and_cancel(session_factory, tmp_path):
    app, _user, agent = await _app(session_factory, GatedLLM(), tmp_path)
    async with _client(app) as client:
        first = asyncio.create_task(
            client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "q1"})
        )
        session_id = run_id = None
        for _ in range(100):
            rows = (await client.get("/api/v1/sessions")).json()
            if rows and rows[0]["active_run_id"]:
                session_id, run_id = rows[0]["id"], rows[0]["active_run_id"]
                break
            await asyncio.sleep(0.01)
        assert run_id is not None
        conflict = await client.post(
            f"/api/v1/agents/{agent.id}/runs", json={"session_id": session_id, "content": "q2"}
        )
        assert conflict.status_code == 409
        cancelled = await client.post(f"/api/v1/runs/{run_id}/cancel")
        assert cancelled.status_code == 200 and cancelled.json()["status"] == "cancelled"
        resp = await asyncio.wait_for(first, timeout=5)
        assert resp.status_code == 200
        assert resp.headers["x-session-id"] == session_id and resp.headers["x-run-id"] == run_id
        kinds = [e["type"] for e in _parse_sse(resp.text)]
        assert kinds == ["text_delta", "cancelled"]
        again = await client.post(f"/api/v1/runs/{run_id}/cancel")
        assert again.status_code == 200 and again.json()["status"] == "cancelled"


# 列表摘要带最新 run 状态;详情含 runs;换他人身份列表为空、四处访问全 404
async def test_list_detail_and_ownership(session_factory, tmp_path):
    app, _user, agent = await _app(session_factory, FakeLLM([[TextDelta("hi"), Finish(reason="stop")]]), tmp_path)
    async with _client(app) as client:
        resp = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "q"})
        session_id, run_id = resp.headers["x-session-id"], resp.headers["x-run-id"]
        rows = (await client.get("/api/v1/sessions")).json()
        assert len(rows) == 1 and rows[0]["id"] == session_id
        assert rows[0]["latest_run_status"] == "completed" and rows[0]["active_run_id"] is None
        assert (await client.get(f"/api/v1/sessions?agent_id={agent.id}")).json()[0]["id"] == session_id
        assert (await client.get("/api/v1/sessions?agent_id=nope")).json() == []
        # 换成另一个用户:归属过滤后处处 404
        async with session_factory() as s:
            other = await user_store.create_user(s, "other", hash_password("password123"))
        app.dependency_overrides[get_current_user] = lambda: other
        assert (await client.get("/api/v1/sessions")).json() == []
        assert (await client.get(f"/api/v1/sessions/{session_id}")).status_code == 404
        assert (await client.get(f"/api/v1/runs/{run_id}/events")).status_code == 404
        assert (await client.post(f"/api/v1/runs/{run_id}/cancel")).status_code == 404
        assert (await client.delete(f"/api/v1/sessions/{session_id}")).status_code == 404


# 未完成 run 的详情也带已落库消息:LLM 流失败的 run 只剩首条 user(半截文本未定稿不落库),状态与 error 照常
async def test_failed_run_detail_includes_persisted_messages(session_factory, tmp_path):
    class FailLLM:
        async def stream(self, messages, tools):
            raise RuntimeError("boom")
            yield  # pragma: no cover - 使函数成为 async generator

    app, _user, agent = await _app(session_factory, FailLLM(), tmp_path)
    async with _client(app) as client:
        resp = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "q"})
        session_id = resp.headers["x-session-id"]
        detail = (await client.get(f"/api/v1/sessions/{session_id}")).json()
    run = detail["runs"][0]
    assert run["status"] == "failed" and "boom" in run["error"]
    assert run["messages"] == [{"role": "user", "content": "q"}]


# 已终局 run 在 TTL 内仍按原 seq 重放;after_seq 为负 → 422;cancel 已完成 run 幂等返回 completed
async def test_events_replay_terminal(session_factory, tmp_path):
    app, _user, agent = await _app(session_factory, FakeLLM([[TextDelta("hi"), Finish(reason="stop")]]), tmp_path)
    async with _client(app) as client:
        resp = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "q"})
        run_id = resp.headers["x-run-id"]
        replay = await client.get(f"/api/v1/runs/{run_id}/events", params={"after_seq": 0})
        events = _parse_sse(replay.text)
        assert events == _parse_sse(resp.text)
        assert (await client.get(f"/api/v1/runs/{run_id}/events?after_seq=2")).text == ""
        assert (await client.get(f"/api/v1/runs/{run_id}/events", params={"after_seq": -1})).status_code == 422
        done_cancel = await client.post(f"/api/v1/runs/{run_id}/cancel")
        assert done_cancel.json()["status"] == "completed"


# 单连接池下取消已终局 run:路由检查归属后先还连接,manager 可重新查询并幂等返回。
async def test_cancel_with_single_connection(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'single.db'}", pool_size=1, max_overflow=0, pool_timeout=0.2,
    )
    try:
        await init_db(engine)
        app, _, agent = await _app(make_session_factory(engine), FakeLLM([[Finish(reason="stop")]]), tmp_path)
        async with _client(app) as client:
            start = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "q"})
            run_id = start.headers["x-run-id"]
            cancel = await client.post(f"/api/v1/runs/{run_id}/cancel")
            assert cancel.status_code == 200
            assert cancel.json() == {"id": run_id, "session_id": start.headers["x-session-id"], "status": "completed"}
    finally:
        await engine.dispose()


# 删除 session:204 后详情 404、列表为空
async def test_delete_session(session_factory, tmp_path):
    app, _user, agent = await _app(session_factory, FakeLLM([[TextDelta("hi"), Finish(reason="stop")]]), tmp_path)
    async with _client(app) as client:
        resp = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "q"})
        session_id = resp.headers["x-session-id"]
        assert (await client.delete(f"/api/v1/sessions/{session_id}")).status_code == 204
        assert (await client.get(f"/api/v1/sessions/{session_id}")).status_code == 404
        assert (await client.get("/api/v1/sessions")).json() == []


# 旧 chat 路径下线:POST /api/v1/agents/{id}/chat 不再存在
async def test_legacy_chat_path_gone(session_factory, tmp_path):
    app, _user, agent = await _app(session_factory, FakeLLM([]), tmp_path)
    async with _client(app) as client:
        resp = await client.post(f"/api/v1/agents/{agent.id}/chat", json={"messages": []})
        assert resp.status_code == 404


# Local Session 创建、列表/详情返回 mode 与 workspace_dir、续聊忽略入参覆盖保持锁定、移除配置目录后旧会话仍可续聊
async def test_local_session_api_create_resume_and_mode_lock(session_factory, tmp_path):
    import os

    project = tmp_path / "repo"
    project.mkdir()
    real_project = os.path.realpath(str(project))
    llm = FakeLLM([
        [TextDelta("r1"), Finish(reason="stop")],
        [TextDelta("r2"), Finish(reason="stop")],
        [TextDelta("r3"), Finish(reason="stop")],
    ])
    app, _user, agent = await _app(session_factory, llm, tmp_path)
    async with _client(app) as client:
        assert (await client.patch(f"/api/v1/agents/{agent.id}", json={"local_dirs": [str(project)]})).status_code == 200

        # 默认建 Sandbox 会话
        sbx = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "hello sbx"})
        assert sbx.status_code == 200
        sbx_sid = sbx.headers["x-session-id"]
        sbx_detail = (await client.get(f"/api/v1/sessions/{sbx_sid}")).json()
        assert sbx_detail["mode"] == "sandbox" and sbx_detail["workspace_dir"] is None

        # 建 Local 会话
        loc = await client.post(
            f"/api/v1/agents/{agent.id}/runs",
            json={"content": "hello local", "mode": "local", "workspace_dir": str(project)},
        )
        assert loc.status_code == 200
        loc_sid = loc.headers["x-session-id"]

        listed = {s["id"]: s for s in (await client.get("/api/v1/sessions")).json()}
        assert listed[loc_sid]["mode"] == "local"
        assert listed[loc_sid]["workspace_dir"] == real_project

        # Agent 移除该目录后,已有 Local 会话仍可续聊且忽略试图改成 sandbox 的入参
        assert (await client.patch(f"/api/v1/agents/{agent.id}", json={"local_dirs": []})).status_code == 200
        resumed = await client.post(
            f"/api/v1/agents/{agent.id}/runs",
            json={"session_id": loc_sid, "content": "follow up", "mode": "sandbox", "workspace_dir": "/tmp"},
        )
        assert resumed.status_code == 200
        loc_detail = (await client.get(f"/api/v1/sessions/{loc_sid}")).json()
        assert loc_detail["mode"] == "local" and loc_detail["workspace_dir"] == real_project


# Local Session 校验错误:缺 workspace_dir 400、未在 agent.local_dirs 配置 400、目录在磁盘消失 503
async def test_local_session_api_errors_400_and_503(session_factory, tmp_path):
    import shutil

    configured = tmp_path / "configured"
    unconfigured = tmp_path / "unconfigured"
    configured.mkdir()
    unconfigured.mkdir()

    app, _user, agent = await _app(session_factory, FakeLLM([]), tmp_path)
    async with _client(app) as client:
        assert (await client.patch(f"/api/v1/agents/{agent.id}", json={"local_dirs": [str(configured)]})).status_code == 200

        # 缺 workspace_dir → 400
        r1 = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "hi", "mode": "local"})
        assert r1.status_code == 400

        # 未配置的目录 → 400
        r2 = await client.post(
            f"/api/v1/agents/{agent.id}/runs",
            json={"content": "hi", "mode": "local", "workspace_dir": str(unconfigured)},
        )
        assert r2.status_code == 400

        # 已配置但从磁盘被删 → 503
        shutil.rmtree(configured)
        r3 = await client.post(
            f"/api/v1/agents/{agent.id}/runs",
            json={"content": "hi", "mode": "local", "workspace_dir": str(configured)},
        )
        assert r3.status_code == 503


async def _run_asgi_post(app, path: str, payload: dict, disconnect_evt: asyncio.Event) -> int:
    """直接以 ASGI 协议发起 POST 并在 disconnect_evt 置位时投递 http.disconnect(复现 uvicorn 断连)。"""
    raw = json.dumps(payload).encode()
    body_sent = False
    status_code = 0

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "headers": [(b"content-type", b"application/json")],
        "scheme": "http",
        "server": ("test", 80),
        "client": ("127.0.0.1", 12345),
        "root_path": "",
    }

    async def receive():
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": raw, "more_body": False}
        await disconnect_evt.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = message["status"]

    await app(scope, receive, send)
    return status_code


# 准备阶段断连(草稿会话):客户端在拿到响应头前 abort 时,立即取消 start_run,不建幽灵 session、不调 LLM
async def test_client_disconnect_during_prepare_cancels_start_and_creates_no_session(
    session_factory, tmp_path, monkeypatch,
):
    llm = FakeLLM([[TextDelta("should never run"), Finish(reason="stop")]])
    app, _user, agent = await _app(session_factory, llm, tmp_path)
    in_prepare = asyncio.Event()
    prepare_cancelled = False

    async def slow_prepare(*_args, **_kwargs):
        nonlocal prepare_cancelled
        in_prepare.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            prepare_cancelled = True
            raise

    monkeypatch.setattr(app.state.run_manager, "_prepare_workspace", slow_prepare)
    disconnect_evt = asyncio.Event()
    req_task = asyncio.create_task(
        _run_asgi_post(app, f"/api/v1/agents/{agent.id}/runs", {"content": "hello"}, disconnect_evt)
    )
    await asyncio.wait_for(in_prepare.wait(), timeout=2.0)
    disconnect_evt.set()
    status = await asyncio.wait_for(req_task, timeout=2.0)

    assert status == 499
    assert prepare_cancelled is True
    assert llm.requests == []
    async with _client(app) as client:
        assert (await client.get("/api/v1/sessions")).json() == []


# 临界竞态断连:start_run 恰好刚落库、响应头尚未发出时客户端断开 —— 新建草稿删会话,已有会话取消该 run
async def test_client_disconnect_right_after_start_run_cleans_up_draft_and_cancels_existing(
    session_factory, tmp_path, monkeypatch,
):
    llm = GatedLLM()
    app, user, agent = await _app(session_factory, llm, tmp_path)
    orig_start = app.state.run_manager.start_run

    # 1) 新建草稿:start_run 完成后在返回路由前触发断连 → 必须删掉未交付的新建 session
    disconnect_draft = asyncio.Event()

    async def start_then_disconnect_draft(*args, **kwargs):
        res = await orig_start(*args, **kwargs)
        disconnect_draft.set()
        await asyncio.sleep(0)
        return res

    monkeypatch.setattr(app.state.run_manager, "start_run", start_then_disconnect_draft)
    status1 = await _run_asgi_post(
        app, f"/api/v1/agents/{agent.id}/runs", {"content": "ghost draft"}, disconnect_draft,
    )
    assert status1 == 499
    async with _client(app) as client:
        assert (await client.get("/api/v1/sessions")).json() == []

    # 2) 已有会话:start_run 完成后响应头未发出即断连 → 保留原会话,但新 run 必须被取消而非后台继续跑
    async with session_factory() as s:
        existing, init_run = await store.create_session_and_run(
            s, user_id=user.id, agent_id=agent.id, title="keep", prompt="old",
            initial_messages=[{"role": "user", "content": "old"}],
        )
        await store.finish_run(s, init_run.id, "completed")

    disconnect_existing = asyncio.Event()

    async def start_then_disconnect_existing(*args, **kwargs):
        res = await orig_start(*args, **kwargs)
        disconnect_existing.set()
        await asyncio.sleep(0)
        return res

    monkeypatch.setattr(app.state.run_manager, "start_run", start_then_disconnect_existing)
    status2 = await _run_asgi_post(
        app,
        f"/api/v1/agents/{agent.id}/runs",
        {"session_id": existing.id, "content": "aborted follow up"},
        disconnect_existing,
    )
    assert status2 == 499
    async with session_factory() as s:
        assert await store.get_owned_session(s, user.id, existing.id) is not None
        runs = await store.list_runs(s, existing.id)
        assert len(runs) == 2 and runs[-1].status == "cancelled"
        assert await store.has_running_run(s, existing.id) is False


# A2A 子会话在列表与详情返回完整来源字段;原主会话删除后 parent_session_exists 置 False 且不报错
async def test_a2a_session_origin_fields_and_deleted_parent_fallback(session_factory, tmp_path):
    app, user, parent_agent = await _app(session_factory, FakeLLM([]), tmp_path)
    async with session_factory() as s:
        child_agent = await agent_store.create_agent(s, name="reviewer")
        parent_sess, parent_run = await store.create_session_and_run(
            s, user_id=user.id, agent_id=parent_agent.id, title="并行代码审查", prompt="审查",
            initial_messages=[{"role": "user", "content": "审查"}],
        )
        await store.finish_run(s, parent_run.id, "completed")
        child_sess, child_run = await store.create_session_and_run(
            s, user_id=user.id, agent_id=child_agent.id, title="审查 loop.py", prompt="审查 loop.py",
            initial_messages=[{"role": "user", "content": "审查 loop.py"}],
            trigger="a2a", parent_session_id=parent_sess.id, parent_agent_id=parent_agent.id,
        )
        await store.finish_run(s, child_run.id, "completed")

    async with _client(app) as client:
        listed = {s["id"]: s for s in (await client.get("/api/v1/sessions")).json()}
        assert listed[parent_sess.id]["trigger"] == "user"
        assert listed[parent_sess.id]["parent_session_id"] is None
        assert listed[child_sess.id]["trigger"] == "a2a"
        assert listed[child_sess.id]["parent_session_id"] == parent_sess.id
        assert listed[child_sess.id]["parent_agent_id"] == parent_agent.id
        assert listed[child_sess.id]["parent_agent_name"] == "bot"
        assert listed[child_sess.id]["parent_session_title"] == "并行代码审查"
        assert listed[child_sess.id]["parent_session_exists"] is True

        detail = (await client.get(f"/api/v1/sessions/{child_sess.id}")).json()
        assert detail["trigger"] == "a2a"
        assert detail["parent_session_exists"] is True
        assert detail["parent_session_title"] == "并行代码审查"

        # 删除主会话后,子会话仍可正常查询且返回 parent_session_exists=False
        assert (await client.delete(f"/api/v1/sessions/{parent_sess.id}")).status_code == 204
        detail_after = (await client.get(f"/api/v1/sessions/{child_sess.id}")).json()
        assert detail_after["parent_session_id"] == parent_sess.id
        assert detail_after["parent_session_exists"] is False
        assert detail_after["parent_session_title"] is None
        assert detail_after["parent_agent_name"] == "bot"


