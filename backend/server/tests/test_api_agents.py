"""agents CRUD 路由测试:经 ASGITransport 直连 + SQLite 内存库,不起真实端口、不连 MySQL。"""

import hashlib

import httpx
import pytest

from server.agent.agents_md import fetch_agents_md
from server.api.app import create_app
from server.db import agents as store
from server.db import skills as skill_store
from server.storage.local import LocalObjectStorage
from server.tests.helpers import auth_bypass


@pytest.fixture
async def client(session_factory, tmp_path, patch_config):
    """起 app + ASGI client;内存库由 conftest 的 session_factory 提供,对象存储用本地目录。"""
    patch_config({"server": {"enable_local_mode": True}})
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


# 切换、清空和删除 Agent 后,已取到旧 hash 的读者仍可下载每份正文;过期编辑不能覆盖胜者。
async def test_old_agents_md_readers_survive_pointer_changes(client, tmp_path):
    storage = LocalObjectStorage(tmp_path / "obj")
    first = (await client.post("/api/v1/agents", json={"name": "a", "agents_md": "one"})).json()
    url = "/api/v1/agents/" + first["id"]
    second = (await client.patch(url, json={"agents_md": "two"})).json()
    conflict = await client.patch(url, json={"expected_revision": first["revision"], "agents_md": "stale"})
    assert conflict.status_code == 409 and "刷新" in conflict.json()["detail"]
    assert (await client.get(url)).json() == second
    assert (await client.patch(url, json={"agents_md": ""})).status_code == 200
    third = (await client.patch(url, json={"agents_md": "three"})).json()
    assert (await client.delete(url)).status_code == 204
    for version in (first, second, third):
        assert await fetch_agents_md(storage, version["id"], version["agents_md_hash"]) == version["agents_md"]


# 只改目录也会使旧表单过期,旧页面不得用完整表单覆盖目录或删除 Agent。
async def test_agent_revision_covers_dirs_and_name(client, tmp_path):
    first = (await client.post("/api/v1/agents", json={"name": "bot"})).json()
    url = "/api/v1/agents/" + first["id"]
    params = {"expected_revision": first["revision"]}
    changed = (await client.patch(url, json={**params, "local_dirs": [str(tmp_path)]})).json()
    assert changed["revision"] != first["revision"]
    assert (await client.patch(url, json={**params, "name": "old", "local_dirs": []})).status_code == 409
    assert (await client.delete(url, params=params)).status_code == 409
    assert (await client.get(url)).json() == changed
    renamed = await client.patch(url, json={"expected_revision": changed["revision"], "name": "new"})
    assert renamed.json()["revision"] != changed["revision"]


# 已缓存 Agent 被另一事务删除后,更新和侧表替换必须重新确认主行存在,不能写出孤儿。
async def test_stale_agent_after_delete(session_factory, tmp_path):
    async with session_factory() as a, session_factory() as b:
        agent = await store.create_agent(a, "old")
        sid = agent.id
        assert await store.delete_agent(b, sid)
        assert await store.update_agent(a, sid, name="bad") is None
        with pytest.raises(ValueError, match="agent not found"):
            await store.replace_local_dirs(a, sid, [str(tmp_path)])
        with pytest.raises(ValueError, match="agent not found"):
            await skill_store.replace_agent_skills(a, sid, [])
        assert await store.list_local_dirs(a, sid) == []


# 存储层只写入了部分 AGENTS.md 时,不能切换指针,按相同内容重试仍应能修复孤儿对象。
async def test_incomplete_agents_md_upload_can_retry(client, monkeypatch):
    agent = (await client.post("/api/v1/agents", json={"name": "bot", "agents_md": "old"})).json()
    url = "/api/v1/agents/" + agent["id"]
    put = LocalObjectStorage.put
    with monkeypatch.context() as m:
        m.setattr(LocalObjectStorage, "put", lambda self, key, data: put(self, key, data[:-1]))
        failed = await client.patch(url, json={"agents_md": "new"})
        assert failed.status_code == 503
    assert (await client.get(url)).json() == agent
    assert (await client.patch(url, json={"agents_md": "new"})).status_code == 200
    assert (await client.get(url)).json()["agents_md"] == "new"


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


# local_dirs 创建/去重规范化/PATCH 缺省保留与传列表整表替换/删除联动清理
async def test_agent_local_dirs_lifecycle(client, session_factory, tmp_path):
    import os
    from sqlalchemy import select
    from server.db.models import AgentLocalDir

    d1 = tmp_path / "proj-a"
    d2 = tmp_path / "proj-b"
    d1.mkdir()
    d2.mkdir()
    link = tmp_path / "proj-a-link"
    link.symlink_to(d1)

    resp = await client.post(
        "/api/v1/agents",
        json={"name": "local-bot", "local_dirs": [str(d1), str(link), str(d2)]},
    )
    assert resp.status_code == 201
    body = resp.json()
    expected = [os.path.realpath(str(d1)), os.path.realpath(str(d2))]
    assert body["local_dirs"] == expected

    # PATCH 不传 local_dirs 时保持不变
    patched_name = await client.patch(f"/api/v1/agents/{body['id']}", json={"name": "renamed"})
    assert patched_name.status_code == 200
    assert patched_name.json()["local_dirs"] == expected

    # PATCH 传列表时整表替换
    patched_dirs = await client.patch(f"/api/v1/agents/{body['id']}", json={"local_dirs": [str(d2)]})
    assert patched_dirs.status_code == 200
    assert patched_dirs.json()["local_dirs"] == [os.path.realpath(str(d2))]

    # 列表与详情均带 local_dirs
    listed = (await client.get("/api/v1/agents")).json()
    assert listed[0]["local_dirs"] == [os.path.realpath(str(d2))]

    # 删除 Agent 同步清理 agent_local_dirs
    assert (await client.delete(f"/api/v1/agents/{body['id']}")).status_code == 204
    async with session_factory() as s:
        left = list((await s.execute(select(AgentLocalDir))).scalars())
    assert left == []


# local_dirs 非绝对路径 / ~ / 不存在目录 → 创建与更新均返回 400 并附具体路径错误
async def test_agent_local_dirs_rejects_invalid_paths(client, tmp_path):
    for bad in ("rel/path", "~/code", str(tmp_path / "missing")):
        resp = await client.post("/api/v1/agents", json={"name": "bad", "local_dirs": [bad]})
        assert resp.status_code == 400
        assert bad in resp.json()["detail"]

    created = (await client.post("/api/v1/agents", json={"name": "ok"})).json()
    resp = await client.patch(f"/api/v1/agents/{created['id']}", json={"local_dirs": ["~/nope"]})
    assert resp.status_code == 400
    assert "~/nope" in resp.json()["detail"]


# orchestration_targets 生命周期:创建/保序去重/PATCH 缺省保留与替换/CAS 覆盖/禁自选与不存在校验/删目标联动清理
async def test_agent_orchestration_targets_lifecycle_and_cas(client, session_factory):
    from sqlalchemy import select
    from server.db.models import AgentOrchestration

    t1 = (await client.post("/api/v1/agents", json={"name": "reviewer"})).json()
    t2 = (await client.post("/api/v1/agents", json={"name": "writer"})).json()

    # 创建主 Agent 并绑定两个编排目标(去重且保序)
    main = (
        await client.post(
            "/api/v1/agents",
            json={"name": "orchestrator", "orchestration_targets": [t1["id"], t2["id"], t1["id"]]},
        )
    ).json()
    assert [x["agent_id"] for x in main["orchestration_targets"]] == [t1["id"], t2["id"]]
    assert [x["name"] for x in main["orchestration_targets"]] == ["reviewer", "writer"]

    # 列表与详情都返回 orchestration_targets
    listed = {a["id"]: a for a in (await client.get("/api/v1/agents")).json()}
    assert [x["agent_id"] for x in listed[main["id"]]["orchestration_targets"]] == [t1["id"], t2["id"]]

    # 禁止将自身设为编排目标 → 400
    self_err = await client.patch(
        f"/api/v1/agents/{main['id']}",
        json={"orchestration_targets": [main["id"]]},
    )
    assert self_err.status_code == 400

    # 不存在的目标 Agent → 400
    missing_err = await client.patch(
        f"/api/v1/agents/{main['id']}",
        json={"orchestration_targets": ["nonexistent-agent"]},
    )
    assert missing_err.status_code == 400

    # expected_revision 覆盖 orchestration_targets:改目标后 revision 变化,旧 revision 提交 409
    updated = (
        await client.patch(
            f"/api/v1/agents/{main['id']}",
            json={"expected_revision": main["revision"], "orchestration_targets": [t2["id"], t1["id"]]},
        )
    ).json()
    assert updated["revision"] != main["revision"]
    assert [x["agent_id"] for x in updated["orchestration_targets"]] == [t2["id"], t1["id"]]
    stale = await client.patch(
        f"/api/v1/agents/{main['id']}",
        json={"expected_revision": main["revision"], "orchestration_targets": []},
    )
    assert stale.status_code == 409

    # 删除目标 Agent t1 时自动清理引用关系,主 Agent 只剩 t2
    assert (await client.delete(f"/api/v1/agents/{t1['id']}")).status_code == 204
    after_del = (await client.get(f"/api/v1/agents/{main['id']}")).json()
    assert [x["agent_id"] for x in after_del["orchestration_targets"]] == [t2["id"]]

    # 删除主 Agent 时清理剩余关联行
    assert (await client.delete(f"/api/v1/agents/{main['id']}")).status_code == 204
    async with session_factory() as s:
        assert list((await s.execute(select(AgentOrchestration))).scalars()) == []


