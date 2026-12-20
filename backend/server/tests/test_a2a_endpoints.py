"""A2A 协议端点测试:AgentCard 组装、JSON-RPC(message/send, message/stream SSE, tasks/get, tasks/cancel)、鉴权与深度防环。"""

import asyncio
import json

import httpx
import pytest
from a2a.compat.v0_3 import types as v03

from server.api.app import create_app
from server.auth.jwt import issue_a2a_token, issue_token
from server.auth.password import hash_password
from server.db import agents as agent_store
from server.db import sessions as session_store
from server.db import skills as skill_store
from server.db import users as user_store
from server.llm.openai_client import Finish, TextDelta
from server.settings import Settings
from server.storage.local import LocalObjectStorage


class FakeLLM:
    def __init__(self, turns):
        self._turns = list(turns)
        self.requests = []

    async def stream(self, messages, tools):
        self.requests.append(list(messages))
        for ev in self._turns.pop(0):
            yield ev


class GatedLLM:
    def __init__(self):
        self.started = asyncio.Event()
        self.gate = asyncio.Event()

    async def stream(self, messages, tools):
        yield TextDelta("working...")
        self.started.set()
        await self.gate.wait()
        yield TextDelta("done")
        yield Finish(reason="stop")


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
        a2a_base_url="http://test",
        a2a_max_depth=max_depth,
    )


async def _setup_app(session_factory, tmp_path, llm, *, max_depth: int = 3):
    settings = _settings(tmp_path, max_depth=max_depth)
    app = create_app(
        llm=llm,
        session_factory=session_factory,
        settings=settings,
        storage=LocalObjectStorage(tmp_path / "obj"),
    )
    async with session_factory() as s:
        user = await user_store.create_user(s, "a2a-user", hash_password("password123"))
        agent = await agent_store.create_agent(s, name="代码审查专家")
    token = issue_a2a_token(settings.jwt_secret, user.id, ttl_secs=300)
    return app, settings, user, agent, token


def _parse_sse(text: str) -> list[dict]:
    return [
        json.loads(line.removeprefix("data: "))
        for line in text.splitlines()
        if line.startswith("data: ")
    ]


# 场景 1:AgentCard 端点鉴权校验、返回符合 a2a-sdk 规范的 AgentCard(含绑定 skills),未知 Agent 返回 404
async def test_a2a_agent_card_and_auth(session_factory, tmp_path):
    app, settings, user, agent, a2a_token = await _setup_app(session_factory, tmp_path, FakeLLM([]))
    async with session_factory() as s:
        from server.db.models import Skill, SkillVersion

        skill = Skill(id=Skill.new_id(), name="sql-audit", description="审计 SQL 索引与锁顺序", created_by=user.id)
        s.add(skill)
        await s.flush()
        ver = SkillVersion(
            id=SkillVersion.new_id(), skill_id=skill.id, version_no=1, content_hash="h1", artifact_key="k1",
            manifest={"files": {}}, file_count=1, size_bytes=10, published_by=user.id,
        )
        s.add(ver)
        await s.flush()
        await skill_store.replace_agent_skills(s, agent.id, [{"skill_id": skill.id, "version_id": ver.id}])
        await s.commit()

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # 无鉴权 → 401
        unauth = await client.get(f"/a2a/agents/{agent.id}/.well-known/agent-card.json")
        assert unauth.status_code == 401

        # A2A Bearer JWT 正常返回合法 AgentCard
        resp = await client.get(
            f"/a2a/agents/{agent.id}/.well-known/agent-card.json",
            headers={"Authorization": f"Bearer {a2a_token}"},
        )
        assert resp.status_code == 200
        card = v03.AgentCard.model_validate(resp.json())
        assert card.name == "代码审查专家"
        assert card.capabilities.streaming is True
        assert card.url == f"http://test/a2a/agents/{agent.id}"
        assert len(card.skills) == 1
        assert card.skills[0].name == "sql-audit"
        assert card.skills[0].description == "审计 SQL 索引与锁顺序"

        # 标准登录 JWT(已写入 Redis 白名单)同样可用
        login_token = issue_token(settings.jwt_secret, user.id, 300)
        from server.auth.jwt import parse_token
        await app.state.sessions.grant(parse_token(settings.jwt_secret, login_token)["jti"], user.id, 300)
        resp_login = await client.get(
            f"/a2a/agents/{agent.id}/.well-known/agent-card.json",
            headers={"Authorization": f"Bearer {login_token}"},
        )
        assert resp_login.status_code == 200

        # 不存在的 Agent → 404
        missing = await client.get(
            "/a2a/agents/nope/.well-known/agent-card.json",
            headers={"Authorization": f"Bearer {a2a_token}"},
        )
        assert missing.status_code == 404


# 场景 2:message/send 创建 trigger=a2a 子会话并返回终局 Task;携带 contextId 可在同子会话续聊
async def test_a2a_message_send_and_context_reuse(session_factory, tmp_path):
    llm = FakeLLM([
        [TextDelta("首轮审计通过"), Finish(reason="stop")],
        [TextDelta("续聊补充说明"), Finish(reason="stop")],
    ])
    app, _settings, user, agent, token = await _setup_app(session_factory, tmp_path, llm)
    headers = {"Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        r1 = await client.post(
            f"/a2a/agents/{agent.id}",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": "req-1",
                "method": "message/send",
                "params": {
                    "message": {
                        "kind": "message",
                        "messageId": "m1",
                        "role": "user",
                        "parts": [{"kind": "text", "text": "审查 loop.py"}],
                        "metadata": {"call_depth": 1, "parent_session_id": "parent-s1", "parent_agent_id": "parent-a1"},
                    }
                },
            },
        )
        assert r1.status_code == 200
        body1 = r1.json()
        assert body1["id"] == "req-1"
        task1 = v03.Task.model_validate(body1["result"])
        assert task1.status.state == v03.TaskState.completed
        assert task1.context_id and task1.id
        assert task1.artifacts and task1.artifacts[0].parts[0].root.text == "首轮审计通过"

        # 核验子会话落库带 trigger=a2a 与 parent_* 字段
        async with session_factory() as s:
            child_sess = await session_store.get_owned_session(s, user.id, task1.context_id)
        assert child_sess is not None
        assert child_sess.trigger == "a2a"
        assert child_sess.parent_session_id == "parent-s1"
        assert child_sess.parent_agent_id == "parent-a1"

        # 携带 contextId 续聊:复用同一子会话产生新 run
        r2 = await client.post(
            f"/a2a/agents/{agent.id}",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": "req-2",
                "method": "message/send",
                "params": {
                    "message": {
                        "kind": "message",
                        "messageId": "m2",
                        "role": "user",
                        "contextId": task1.context_id,
                        "parts": [{"kind": "text", "text": "继续补充"}],
                    }
                },
            },
        )
        task2 = v03.Task.model_validate(r2.json()["result"])
        assert task2.context_id == task1.context_id
        assert task2.id != task1.id
        assert task2.artifacts[0].parts[0].root.text == "续聊补充说明"


# 场景 3:message/stream SSE —— 首帧即含 contextId 与 working,后续输出 artifact-update 与 completed final=true,鉴权与流式均不占 DB 连接
async def test_a2a_message_stream_sse_frames_and_headers(session_factory, tmp_path):
    pool = session_factory.kw["bind"].pool
    checked_out_during_stream: list[int] = []

    class ObservingLLM:
        async def stream(self, messages, tools):
            checked_out_during_stream.append(pool.checkedout())
            yield TextDelta("分段1")
            yield TextDelta("分段2")
            yield Finish(reason="stop")

    app, _settings, _user, agent, token = await _setup_app(session_factory, tmp_path, ObservingLLM())
    headers = {"Authorization": f"Bearer {token}"}
    checked_out_before_start: list[int] = []
    orig_start = app.state.run_manager.start_run

    async def _wrapped_start(*args, **kwargs):
        checked_out_before_start.append(pool.checkedout())
        return await orig_start(*args, **kwargs)

    app.state.run_manager.start_run = _wrapped_start

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        resp = await client.post(
            f"/a2a/agents/{agent.id}",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": "stream-1",
                "method": "message/stream",
                "params": {
                    "message": {
                        "kind": "message",
                        "messageId": "m-s1",
                        "role": "user",
                        "parts": [{"kind": "text", "text": "流式输出"}],
                    }
                },
            },
        )
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        assert "no-cache" in resp.headers["cache-control"]
        assert "no-store" in resp.headers["cache-control"]
        assert resp.headers["x-accel-buffering"] == "no"

        frames = _parse_sse(resp.text)
        assert len(frames) >= 4
        # 第 1 帧:Task(working) 含 id 与 contextId
        first = v03.Task.model_validate(frames[0]["result"])
        assert first.kind == "task"
        assert first.status.state == v03.TaskState.working
        assert first.id and first.context_id

        # 中间帧:artifact-update 增量文本
        artifacts = [
            v03.TaskArtifactUpdateEvent.model_validate(f["result"])
            for f in frames[1:-1]
            if f["result"].get("kind") == "artifact-update"
        ]
        assert "".join(a.artifact.parts[0].root.text for a in artifacts) == "分段1分段2"

        # 终局帧:status-update(completed, final=True)
        final = v03.TaskStatusUpdateEvent.model_validate(frames[-1]["result"])
        assert final.kind == "status-update"
        assert final.status.state == v03.TaskState.completed
        assert final.final is True
        assert final.task_id == first.id and final.context_id == first.context_id
        assert checked_out_before_start == [0]
        assert checked_out_during_stream == [0]


# 场景 4:tasks/get 读 DB 真源(跨用户返回 TaskNotFound);tasks/cancel 经 RunManager 取消运行中子 run 并返回 canceled
async def test_a2a_tasks_get_and_cancel(session_factory, tmp_path):
    llm = GatedLLM()
    app, settings, user, agent, token = await _setup_app(session_factory, tmp_path, llm)
    async with session_factory() as s:
        other_user = await user_store.create_user(s, "other-a2a", hash_password("password123"))
    other_token = issue_a2a_token(settings.jwt_secret, other_user.id, ttl_secs=300)

    # 启动运行中的子 run
    sid, rid = await app.state.run_manager.start_run(
        user_id=user.id, agent_id=agent.id, session_id=None, content="长任务",
        trigger="a2a", parent_session_id="p1", parent_agent_id="pa1",
    )
    await asyncio.wait_for(llm.started.wait(), timeout=2.0)

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # tasks/get 查 running 任务 → working
        g1 = await client.post(
            f"/a2a/agents/{agent.id}",
            headers={"Authorization": f"Bearer {token}"},
            json={"jsonrpc": "2.0", "id": "g1", "method": "tasks/get", "params": {"id": rid}},
        )
        t_running = v03.Task.model_validate(g1.json()["result"])
        assert t_running.id == rid and t_running.context_id == sid
        assert t_running.status.state == v03.TaskState.working

        # 越权查他人任务 → JSON-RPC TaskNotFound(-32001)
        g_other = await client.post(
            f"/a2a/agents/{agent.id}",
            headers={"Authorization": f"Bearer {other_token}"},
            json={"jsonrpc": "2.0", "id": "g2", "method": "tasks/get", "params": {"id": rid}},
        )
        assert g_other.json()["error"]["code"] == -32001

        # tasks/cancel 停止子 run → canceled
        c1 = await client.post(
            f"/a2a/agents/{agent.id}",
            headers={"Authorization": f"Bearer {token}"},
            json={"jsonrpc": "2.0", "id": "c1", "method": "tasks/cancel", "params": {"id": rid}},
        )
        t_canceled = v03.Task.model_validate(c1.json()["result"])
        assert t_canceled.status.state == v03.TaskState.canceled

        # 再查 tasks/get 确认 DB 真源已是 canceled
        g3 = await client.post(
            f"/a2a/agents/{agent.id}",
            headers={"Authorization": f"Bearer {token}"},
            json={"jsonrpc": "2.0", "id": "g3", "method": "tasks/get", "params": {"id": rid}},
        )
        assert v03.Task.model_validate(g3.json()["result"]).status.state == v03.TaskState.canceled


# 场景 5:循环深度保护(call_depth > a2a_max_depth)、空消息与未知 JSON-RPC 方法均返回标准错误且不触碰 LLM
async def test_a2a_depth_limit_and_error_codes(session_factory, tmp_path):
    llm = FakeLLM([])
    app, _settings, _user, agent, token = await _setup_app(session_factory, tmp_path, llm, max_depth=2)
    headers = {"Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        # 超过 max_depth=2 → -32602
        over = await client.post(
            f"/a2a/agents/{agent.id}",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": "d1",
                "method": "message/stream",
                "params": {
                    "message": {
                        "kind": "message",
                        "messageId": "m-d1",
                        "role": "user",
                        "parts": [{"kind": "text", "text": "无限嵌套"}],
                        "metadata": {"call_depth": 3},
                    }
                },
            },
        )
        assert over.status_code == 200
        assert over.json()["error"]["code"] == -32602
        assert "深度" in over.json()["error"]["message"]

        # 空白文本 → -32602
        blank = await client.post(
            f"/a2a/agents/{agent.id}",
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": "b1",
                "method": "message/send",
                "params": {
                    "message": {
                        "kind": "message",
                        "messageId": "m-b1",
                        "role": "user",
                        "parts": [{"kind": "text", "text": "   "}],
                    }
                },
            },
        )
        assert blank.json()["error"]["code"] == -32602

        # 未知方法 → -32601
        unknown = await client.post(
            f"/a2a/agents/{agent.id}",
            headers=headers,
            json={"jsonrpc": "2.0", "id": "u1", "method": "tasks/unknown", "params": {}},
        )
        assert unknown.json()["error"]["code"] == -32601
        assert llm.requests == []
