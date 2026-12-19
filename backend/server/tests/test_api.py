"""api 层 runs 测试:POST /api/v1/agents/{id}/runs 的 SSE 契约(由旧 chat 测试迁移),
经 ASGITransport 直连,不起真实端口。skills 接线断言保留:system 注入与 /skill 展开。"""

import json

import httpx

from server.api.app import create_app
from server.db import agents as store
from server.llm.openai_client import Finish, TextDelta, ToolCallDelta
from server.tests.helpers import auth_bypass


class FakeLLM:
    """按脚本回放的假模型;记录每次收到的 messages 供注入断言。"""

    def __init__(self, turns):
        self._turns = list(turns)
        self.requests = []

    async def stream(self, messages, tools):
        self.requests.append(list(messages))
        for event in self._turns.pop(0):
            yield event


def _parse_sse(text) -> list[dict]:
    """把 SSE 文本解析回事件 dict 列表。"""
    return [
        json.loads(line.removeprefix("data: "))
        for line in text.splitlines()
        if line.startswith("data: ")
    ]


async def _make_agent(session_factory, name="bot", agents_md="", storage=None):
    """绕过 HTTP 直接用 store 建 agent;给了 agents_md 就发布并写 hash 指针。"""
    async with session_factory() as s:
        agent = await store.create_agent(s, name=name)
    if agents_md:
        from server.agent.agents_md import publish_agents_md

        h = await publish_agents_md(storage, agent.id, agents_md)
        async with session_factory() as s:
            await store.update_agent(s, agent.id, agents_md_hash=h)
        agent.agents_md_hash = h
    return agent


async def _app(session_factory, llm, settings=None, storage=None):
    app = create_app(llm=llm, session_factory=session_factory, settings=settings, storage=storage)
    await auth_bypass(app, session_factory)
    return app


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def _run(client, agent_id, content, session_id=None):
    body = {"content": content}
    if session_id is not None:
        body["session_id"] = session_id
    return await client.post(f"/api/v1/agents/{agent_id}/runs", json=body)


# 基本路径:纯文本回复 —— 200、SSE content-type、事件带 seq、done 已瘦身不带 messages;
# 完整历史改由 GET /sessions/{id} 的 run.messages 提供(后端权威)
async def test_run_streams_sse(session_factory):
    agent = await _make_agent(session_factory)
    app = await _app(session_factory, FakeLLM([[TextDelta("hi"), Finish(reason="stop")]]))
    async with _client(app) as client:
        resp = await _run(client, agent.id, "hello")
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        events = _parse_sse(resp.text)
        assert events[0] == {"type": "text_delta", "seq": 1, "content": "hi"}
        assert events[-1] == {"type": "done", "seq": 2, "status": "completed"}
        detail = (await client.get(f"/api/v1/sessions/{resp.headers['x-session-id']}")).json()
    assert detail["runs"][0]["messages"] == [
        {"role": "user", "content": "hello"},
        {"role": "assistant", "content": "hi"},
    ]


# 工具回合:tool_start / tool_end 事件也按顺序出现在 SSE 流里
async def test_run_streams_tool_events(session_factory):
    agent = await _make_agent(session_factory)
    llm = FakeLLM(
        [
            [ToolCallDelta(index=0, id="c1", name="bash", args_fragment='{"command": "echo ok"}'), Finish(reason="tool_calls")],
            [TextDelta("done"), Finish(reason="stop")],
        ]
    )
    app = await _app(session_factory, llm)
    async with _client(app) as client:
        resp = await _run(client, agent.id, "run echo")
    kinds = [e["type"] for e in _parse_sse(resp.text)]
    assert kinds == ["tool_start", "tool_end", "text_delta", "done"]


# AGENTS.md 注入:LLM 收到的历史头部是 system 消息;落库的 run.messages 不含 system
async def test_run_injects_agents_md(session_factory, tmp_path, monkeypatch):
    from server.storage.local import LocalObjectStorage

    monkeypatch.setenv("HOME", str(tmp_path))
    storage = LocalObjectStorage(tmp_path / "obj")
    agent = await _make_agent(session_factory, agents_md="you write", storage=storage)
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")]])
    app = await _app(session_factory, llm, settings=_skills_settings(tmp_path), storage=storage)
    async with _client(app) as client:
        resp = await _run(client, agent.id, "hello")
        detail = (await client.get(f"/api/v1/sessions/{resp.headers['x-session-id']}")).json()
    assert llm.requests[0][0] == {"role": "system", "content": "you write"}
    assert detail["runs"][0]["messages"][0]["role"] == "user"


# agent 不存在:404,且不触碰 LLM(turns 未消耗、无请求记录)
async def test_run_unknown_agent_404(session_factory):
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")]])
    app = await _app(session_factory, llm)
    async with _client(app) as client:
        resp = await _run(client, "no-such-id", "hi")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "agent not found"
    assert llm.requests == []


# 旧 chat 路径已下线:单 agent 路径与按 agent 路径都不再存在
async def test_legacy_chat_paths_gone(session_factory):
    agent = await _make_agent(session_factory)
    app = await _app(session_factory, FakeLLM([]))
    async with _client(app) as client:
        assert (await client.post("/api/v1/chat", json={"messages": []})).status_code == 404
        resp = await client.post(f"/api/v1/agents/{agent.id}/chat", json={"messages": []})
        assert resp.status_code == 404


# 请求体缺 content 或空白:pydantic 校验拒绝,返回 422(还没碰 LLM)
async def test_run_rejects_missing_or_blank_content(session_factory):
    agent = await _make_agent(session_factory)
    app = await _app(session_factory, FakeLLM([]))
    async with _client(app) as client:
        assert (await client.post(f"/api/v1/agents/{agent.id}/runs", json={})).status_code == 422
        resp = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "  "})
        assert resp.status_code == 422


# ---------- skills 接线(绑定版本经对象存储注入沙箱) ----------


def _skills_settings(tmp_path) -> "Settings":
    """可控 workspace_root 的 settings:本地沙箱挂载点落在它下面。"""
    from server.settings import Settings

    return Settings(
        api_key="sk-test",
        base_url=None,
        model="test",
        workspace_root=str(tmp_path),
        database_url="sqlite+aiosqlite://",
        jwt_secret="test-secret",
        redis_url="redis://localhost:6379/0",
        token_ttl_secs=7200,
        sandbox_local_simulation=True,
    )


async def _bind_demo_skill(session_factory, agent_id, storage):
    """把 demo skill 导入中央库并绑定到 agent(run 前会同步进沙箱)。"""
    import io as _io
    import zipfile as _zipfile

    from server.db import skills as skill_store
    from server.skills import library

    buf = _io.BytesIO()
    with _zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("demo/SKILL.md", "---\nname: demo\ndescription: Demo skill.\n---\nstep for $ARGUMENTS")
    async with session_factory() as s:
        results = await library.import_zip(s, storage, buf.getvalue())
        _skill, version, _created = results[0]
        await skill_store.replace_agent_skills(s, agent_id, [{"skill_id": _skill.id, "version_id": version.id}])
        await s.commit()


# skills 段追加到 AGENTS.md 尾部:同一条 system 消息,元数据不进历史
async def test_run_appends_skills_section(session_factory, tmp_path):
    from server.storage.local import LocalObjectStorage

    storage = LocalObjectStorage(tmp_path / "obj")
    agent = await _make_agent(session_factory, agents_md="you write", storage=storage)
    await _bind_demo_skill(session_factory, agent.id, storage)
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")]])
    app = await _app(session_factory, llm, settings=_skills_settings(tmp_path), storage=storage)
    async with _client(app) as client:
        await _run(client, agent.id, "hello")
    sys = llm.requests[0][0]["content"]
    assert sys.startswith("you write")
    assert "<skills>" in sys and "- demo: Demo skill." in sys


# /skill:name 在 user 消息中被展开:命令子串移除,块含替换后的正文
async def test_run_expands_skill_command(session_factory, tmp_path):
    from server.storage.local import LocalObjectStorage

    storage = LocalObjectStorage(tmp_path / "obj")
    agent = await _make_agent(session_factory)
    await _bind_demo_skill(session_factory, agent.id, storage)
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")]])
    app = await _app(session_factory, llm, settings=_skills_settings(tmp_path), storage=storage)
    async with _client(app) as client:
        await _run(client, agent.id, "/skill:demo fix it")
    last_user = [m for m in llm.requests[0] if m["role"] == "user"][-1]
    assert "/skill:demo" not in last_user["content"]
    assert 'loaded_skill name="demo"' in last_user["content"]
    assert "step for fix it" in last_user["content"]
