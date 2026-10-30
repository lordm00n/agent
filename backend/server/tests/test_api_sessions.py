"""api 层 sessions/runs 测试:新契约的响应头、状态码、越权与重订阅(spec §5)。"""

import asyncio
import json

import httpx
import pytest

from server.api.app import create_app
from server.api.deps import get_current_user
from server.auth.password import hash_password
from server.db import agents as agent_store
from server.db import users as user_store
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
        database_url="sqlite+aiosqlite://", jwt_secret="test-secret",
        redis_url="redis://localhost:6379/0", token_ttl_secs=7200,
    )


async def _app(session_factory, llm, tmp_path, system_prompt=""):
    app = create_app(llm=llm, session_factory=session_factory, settings=_settings(tmp_path))
    user = await auth_bypass(app, session_factory)
    async with session_factory() as s:
        agent = await agent_store.create_agent(s, name="bot", system_prompt=system_prompt)
    return app, user, agent


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


def _parse_sse(text) -> list[dict]:
    return [
        json.loads(line.removeprefix("data: "))
        for line in text.splitlines()
        if line.startswith("data: ")
    ]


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
            other = await agent_store.create_agent(s, name="other", system_prompt="")
        mismatched = await client.post(
            f"/api/v1/agents/{other.id}/runs", json={"session_id": session_id, "content": "q2"}
        )
        assert mismatched.status_code == 404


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


# 已终局 run 重订阅:只收到一个合成终局事件;after_seq 为负 → 422;cancel 已完成 run 幂等返回 completed
async def test_events_synthetic_terminal(session_factory, tmp_path):
    app, _user, agent = await _app(session_factory, FakeLLM([[TextDelta("hi"), Finish(reason="stop")]]), tmp_path)
    async with _client(app) as client:
        resp = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "q"})
        run_id = resp.headers["x-run-id"]
        replay = await client.get(f"/api/v1/runs/{run_id}/events", params={"after_seq": 0})
        events = _parse_sse(replay.text)
        assert events == [{"type": "done", "seq": 1, "status": "completed"}]
        assert (await client.get(f"/api/v1/runs/{run_id}/events", params={"after_seq": -1})).status_code == 422
        done_cancel = await client.post(f"/api/v1/runs/{run_id}/cancel")
        assert done_cancel.json()["status"] == "completed"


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
