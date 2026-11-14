"""agents CRUD 路由测试:经 ASGITransport 直连 + SQLite 内存库,不起真实端口、不连 MySQL。"""

import hashlib

import httpx
import pytest

from server.api.app import create_app
from server.storage.local import LocalObjectStorage
from server.tests.helpers import auth_bypass


@pytest.fixture
async def client(session_factory, tmp_path):
    """起 app + ASGI client;内存库由 conftest 的 session_factory 提供,对象存储用本地目录。"""
    app = create_app(session_factory=session_factory, storage=LocalObjectStorage(tmp_path / "obj"))
    await auth_bypass(app, session_factory)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


# 创建:返回 201,id 由服务端生成,非默认 agent,无 AGENTS.md 时 hash 为空、正文为 null
async def test_create_agent(client):
    resp = await client.post("/api/v1/agents", json={"name": "writer"})
    assert resp.status_code == 201
    body = resp.json()
    assert body["name"] == "writer"
    assert body["agents_md_hash"] == ""
    assert body["agents_md"] is None
    assert "system_prompt" not in body
    assert body["is_default"] is False
    assert body["id"]


# 创建时带 AGENTS.md:正文回填,hash 为 sha256,单查能读回一致正文
async def test_create_agent_with_agents_md(client):
    resp = await client.post("/api/v1/agents", json={"name": "writer", "agents_md": "# rules"})
    assert resp.status_code == 201
    body = resp.json()
    assert body["agents_md"] == "# rules"
    assert body["agents_md_hash"] == hashlib.sha256(b"# rules").hexdigest()
    got = (await client.get(f"/api/v1/agents/{body['id']}")).json()
    assert got == body


# 列表不回填正文(避免逐个下载),只带 hash 供前端显示已配置标记
async def test_list_agents_omits_agents_md_body(client):
    await client.post("/api/v1/agents", json={"name": "writer", "agents_md": "# rules"})
    listed = (await client.get("/api/v1/agents")).json()
    assert listed[0]["agents_md"] is None
    assert listed[0]["agents_md_hash"] == hashlib.sha256(b"# rules").hexdigest()


# 创建:缺 name 被 pydantic 拒绝,422
async def test_create_agent_requires_name(client):
    resp = await client.post("/api/v1/agents", json={"agents_md": "x"})
    assert resp.status_code == 422


# 列表:包含已创建的 agent(排序不作断言,保序问题在 store 层已明确)
async def test_list_agents(client):
    created = (await client.post("/api/v1/agents", json={"name": "a"})).json()
    listed = (await client.get("/api/v1/agents")).json()
    assert [a["id"] for a in listed] == [created["id"]]


# 单查:不存在的 id → 404,统一 detail 文案
async def test_get_missing_agent_404(client):
    resp = await client.get("/api/v1/agents/no-such-id")
    assert resp.status_code == 404
    assert resp.json()["detail"] == "agent not found"


# PATCH:只改传入字段,未传字段保持不变(AGENTS.md 正文在响应回填)
async def test_patch_agent(client):
    created = (await client.post("/api/v1/agents", json={"name": "old", "agents_md": "# keep"})).json()
    resp = await client.patch(f"/api/v1/agents/{created['id']}", json={"name": "new"})
    assert resp.status_code == 200
    assert resp.json()["name"] == "new"
    assert resp.json()["agents_md"] == "# keep"


# PATCH 传空串清空 AGENTS.md:hash 置空,单查正文为 null
async def test_patch_agent_clears_agents_md(client):
    created = (await client.post("/api/v1/agents", json={"name": "a", "agents_md": "# x"})).json()
    resp = await client.patch(f"/api/v1/agents/{created['id']}", json={"agents_md": ""})
    assert resp.status_code == 200
    assert resp.json()["agents_md_hash"] == ""
    got = (await client.get(f"/api/v1/agents/{created['id']}")).json()
    assert got["agents_md"] is None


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


# 存储未配置时带 AGENTS.md 创建 → 503;不带则正常创建
async def test_create_agents_md_without_storage_503(session_factory):
    app = create_app(session_factory=session_factory, storage=None)
    # create_app 在 storage=None 时按 settings 建默认存储;测试环境无七牛配置故为 None
    await auth_bypass(app, session_factory)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        resp = await c.post("/api/v1/agents", json={"name": "a", "agents_md": "# x"})
        assert resp.status_code == 503
        resp = await c.post("/api/v1/agents", json={"name": "a"})
        assert resp.status_code == 201
