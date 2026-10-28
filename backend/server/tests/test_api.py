"""api 层 chat 测试:POST /api/v1/agents/{id}/chat 的 SSE,经 ASGITransport 直连,不起真实端口。"""

import json

import httpx

from server.api.app import create_app
from server.db import agents as store
from server.llm.openai_client import Finish, TextDelta, ToolCallDelta
from server.tests.helpers import auth_bypass


class FakeLLM:
    """按脚本回放的假模型,同 test_loop;额外记录收到的 messages 供注入断言。"""

    def __init__(self, turns):
        self._turns = list(turns)
        self.seen_messages = None

    async def stream(self, messages, tools):
        self.seen_messages = messages
        for event in self._turns.pop(0):
            yield event


async def _chat(session_factory, llm, agent_id, body, settings=None):
    app = create_app(llm=llm, session_factory=session_factory, settings=settings)
    await auth_bypass(app, session_factory)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(f"/api/v1/agents/{agent_id}/chat", json=body)


def _parse_sse(text) -> list[dict]:
    """把 SSE 文本解析回事件 dict 列表。"""
    return [
        json.loads(line.removeprefix("data: "))
        for line in text.splitlines()
        if line.startswith("data: ")
    ]


async def _make_agent(session_factory, name="bot", system_prompt=""):
    """绕过 HTTP 直接用 store 建 agent,chat 测试不依赖 CRUD 路由。"""
    async with session_factory() as s:
        return await store.create_agent(s, name=name, system_prompt=system_prompt)


# 基本路径:纯文本回复 —— 200、SSE content-type、事件顺序 text_delta → done
async def test_chat_streams_sse(session_factory):
    agent = await _make_agent(session_factory)
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")]])
    resp = await _chat(session_factory, llm, agent.id, {"messages": [{"role": "user", "content": "hello"}]})
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/event-stream")
    events = _parse_sse(resp.text)
    assert events[0] == {"type": "text_delta", "content": "hi"}
    assert events[-1]["type"] == "done"
    assert events[-1]["messages"][0]["role"] == "user"


# 工具回合:tool_start / tool_end 事件也按顺序出现在 SSE 流里
async def test_chat_streams_tool_events(session_factory):
    agent = await _make_agent(session_factory)
    llm = FakeLLM(
        [
            [ToolCallDelta(index=0, id="c1", name="get_current_time", args_fragment=""), Finish(reason="tool_calls")],
            [TextDelta("done"), Finish(reason="stop")],
        ]
    )
    resp = await _chat(session_factory, llm, agent.id, {"messages": [{"role": "user", "content": "time?"}]})
    kinds = [e["type"] for e in _parse_sse(resp.text)]
    assert kinds == ["tool_start", "tool_end", "text_delta", "done"]


# system_prompt 注入:LLM 收到的历史头部是 system 消息;
# done 事件的 messages 把它剥掉 —— 客户端原样回传,契约保持“回传=收到的”。
# HOME 与 workspace_root 都指向空目录:chat 路由两个 skills roots 全部隔离,
# 不受本机 ~/.agents/skills 真实 skill 干扰。
async def test_chat_injects_system_prompt(session_factory, tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    agent = await _make_agent(session_factory, system_prompt="you write")
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")]])
    resp = await _chat(
        session_factory, llm, agent.id,
        {"messages": [{"role": "user", "content": "hello"}]},
        settings=_skills_settings(tmp_path),
    )
    assert llm.seen_messages[0] == {"role": "system", "content": "you write"}
    events = _parse_sse(resp.text)
    assert events[-1]["messages"][0]["role"] == "user"
    events = _parse_sse(resp.text)
    assert events[-1]["messages"][0]["role"] == "user"


# agent 不存在:404,且不触碰 LLM(turns 未消耗、无 messages)
async def test_chat_unknown_agent_404(session_factory):
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")]])
    resp = await _chat(session_factory, llm, "no-such-id", {"messages": [{"role": "user", "content": "hi"}]})
    assert resp.status_code == 404
    assert resp.json()["detail"] == "agent not found"
    assert llm.seen_messages is None


# 旧的单 agent 路径已移除:POST /api/v1/chat 不再存在
async def test_legacy_chat_path_gone(session_factory):
    app = create_app(session_factory=session_factory)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.post("/api/v1/chat", json={"messages": [{"role": "user", "content": "x"}]})
    assert resp.status_code == 404


# 请求体缺 messages 字段:pydantic 校验拒绝,返回 422(还没碰 LLM)
async def test_chat_rejects_missing_messages(session_factory):
    agent = await _make_agent(session_factory)
    resp = await _chat(session_factory, FakeLLM([]), agent.id, {})
    assert resp.status_code == 422


# 请求体里 messages 不是列表:同样 422
async def test_chat_rejects_bad_messages_type(session_factory):
    agent = await _make_agent(session_factory)
    resp = await _chat(session_factory, FakeLLM([]), agent.id, {"messages": "not-a-list"})
    assert resp.status_code == 422


# ---------- skills 接线(workspace_root 下发现 skill)----------


def _skills_settings(tmp_path) -> "Settings":
    """可控 workspace_root 的 settings:chat 路由从它扫 <root>/.agents/skills。"""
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
    )


def _isolate_home(monkeypatch, tmp_path):
    """HOME 指向空目录,隔离 user root ~/.agents/skills(不受本机真实 skill 干扰)。"""
    monkeypatch.setenv("HOME", str(tmp_path / "fake-home"))


def _make_demo_skill(tmp_path):
    d = tmp_path / ".agents" / "skills" / "demo"
    d.mkdir(parents=True)
    (d / "SKILL.md").write_text(
        "---\nname: demo\ndescription: Demo skill.\n---\nstep for $ARGUMENTS", encoding="utf-8"
    )


async def _chat_with_app(session_factory, app, agent_id, body):
    await auth_bypass(app, session_factory)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(f"/api/v1/agents/{agent_id}/chat", json=body)


# skills 段追加到 agent system_prompt 尾部:同一条 system 消息,元数据不进历史
async def test_chat_appends_skills_section(session_factory, tmp_path, monkeypatch):
    _isolate_home(monkeypatch, tmp_path)
    _make_demo_skill(tmp_path)
    agent = await _make_agent(session_factory, system_prompt="you write")
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")]])
    app = create_app(llm=llm, session_factory=session_factory, settings=_skills_settings(tmp_path))
    await _chat_with_app(session_factory, app, agent.id, {"messages": [{"role": "user", "content": "hello"}]})
    sys = llm.seen_messages[0]["content"]
    assert sys.startswith("you write")
    assert "<skills>" in sys and "- demo: Demo skill." in sys


# /skill:name 在最后一条 user 消息中被展开:命令子串移除,块含替换后的正文
async def test_chat_expands_skill_command(session_factory, tmp_path, monkeypatch):
    _isolate_home(monkeypatch, tmp_path)
    _make_demo_skill(tmp_path)
    agent = await _make_agent(session_factory)
    llm = FakeLLM([[TextDelta("hi"), Finish(reason="stop")]])
    app = create_app(llm=llm, session_factory=session_factory, settings=_skills_settings(tmp_path))
    await _chat_with_app(
        session_factory, app, agent.id, {"messages": [{"role": "user", "content": "/skill:demo fix it"}]}
    )
    last_user = [m for m in llm.seen_messages if m["role"] == "user"][-1]
    assert "/skill:demo" not in last_user["content"]
    assert 'loaded_skill name="demo"' in last_user["content"]
    assert "step for fix it" in last_user["content"]
