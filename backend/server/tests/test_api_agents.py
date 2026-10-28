"""agents CRUD 路由测试:经 ASGITransport 直连 + SQLite 内存库,不起真实端口、不连 MySQL。"""

import httpx
import pytest

from server.api.app import create_app
from server.tests.helpers import auth_bypass


@pytest.fixture
async def client(session_factory):
    """起 app + ASGI client;内存库由 conftest 的 session_factory 提供。"""
    app = create_app(session_factory=session_factory)
    await auth_bypass(app, session_factory)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


# 创建:返回 201,body 原样落库,id 由服务端生成,非默认 agent
async def test_create_agent(client):
    resp = await client.post("/api/v1/agents", json={"name": "writer", "system_prompt": "you write"})
    assert resp.status_code == 201
    body = resp.json()
    assert body["name"] == "writer"
    assert body["system_prompt"] == "you write"
    assert body["is_default"] is False
    assert body["id"]


# 创建:system_prompt 可省,缺省为空字符串
async def test_create_agent_prompt_optional(client):
    resp = await client.post("/api/v1/agents", json={"name": "bot"})
    assert resp.status_code == 201
    assert resp.json()["system_prompt"] == ""


# 创建:缺 name 被 pydantic 拒绝,422
async def test_create_agent_requires_name(client):
    resp = await client.post("/api/v1/agents", json={"system_prompt": "x"})
    assert resp.status_code == 422


# 列表:包含已创建的 agent(排序不作断言,保序问题在 store 层已明确)
async def test_list_agents(client):
    created = (await client.post("/api/v1/agents", json={"name": "a"})).json()
    listed = (await client.get("/api/v1/agents")).json()
    assert [a["id"] for a in listed] == [created["id"]]


# 单查:与创建结果一致
async def test_get_agent(client):
    created = (await client.post("/api/v1/agents", json={"name": "writer", "system_prompt": "p"})).json()
    got = (await client.get(f"/api/v1/agents/{created['id']}")).json()
    assert got == created


# 单查:不存在的 id → 404,统一 detail 文案
async def test_get_missing_agent_404(client):
    resp = await client.get("/api/v1/agents/no-such-id")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "agent not found"


# PATCH:只改传入字段,未传字段保持不变
async def test_patch_agent(client):
    created = (await client.post("/api/v1/agents", json={"name": "old", "system_prompt": "keep"})).json()
    resp = await client.patch(f"/api/v1/agents/{created['id']}", json={"name": "new"})
    assert resp.status_code == 200
    assert resp.json()["name"] == "new"
    assert resp.json()["system_prompt"] == "keep"


# PATCH:不存在的 id → 404
async def test_patch_missing_agent_404(client):
    resp = await client.patch("/api/v1/agents/no-such-id", json={"name": "x"})
    assert resp.status_code == 404


# 删除:204 无 body;删后单查 404;重复删 404
async def test_delete_agent(client):
    created = (await client.post("/api/v1/agents", json={"name": "a"})).json()
    resp = await client.delete(f"/api/v1/agents/{created['id']}")
    assert resp.status_code == 204
    assert (await client.get(f"/api/v1/agents/{created['id']}")).status_code == 404
    assert (await client.delete(f"/api/v1/agents/{created['id']}")).status_code == 404
