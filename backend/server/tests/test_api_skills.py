"""Skills 库与 Agent 绑定 API:上传/列表/详情/文件/草稿/发布/绑定回显。"""

import io
import zipfile

import httpx
import pytest

from server.api.app import create_app
from server.storage.base import StorageError
from server.storage.local import LocalObjectStorage
from server.tests.helpers import auth_bypass


@pytest.fixture
async def client(session_factory, tmp_path, patch_config):
    patch_config({"server": {"enable_local_mode": True}})
    storage = LocalObjectStorage(tmp_path / "obj")
    app = create_app(session_factory=session_factory, storage=storage)
    await auth_bypass(app, session_factory)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
        yield c


def _zip_bytes(body="do it", desc="Demo.") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("demo/SKILL.md", f"---\nname: demo\ndescription: {desc}\n---\n{body}")
    return buf.getvalue()


async def _upload(client, body="do it"):
    return await client.post("/api/v1/skills/uploads", files={"file": ("demo.zip", _zip_bytes(body), "application/zip")})


# 上传 ZIP 后列表与详情可见:最新版本 v1、绑定数 0、版本历史含 v1
async def test_upload_list_and_detail(client):
    resp = await _upload(client)
    assert resp.status_code == 200
    skill_id = resp.json()[0]["skill"]["id"]
    listed = (await client.get("/api/v1/skills")).json()
    assert listed[0]["name"] == "demo" and listed[0]["latest_version"]["version_no"] == 1
    detail = (await client.get(f"/api/v1/skills/{skill_id}")).json()
    assert detail["versions"][0]["version_no"] == 1 and detail["bindings"] == []


# 上传响应在 commit 后组装:expire_on_commit=True(模拟 MySQL 无 RETURNING 时服务器默认字段被过期)
# 也必须返回 200,不得因同步访问过期属性触发懒加载而 500(数据已落库、刷新可见)
async def test_upload_returns_200_when_session_expires_on_commit(tmp_path):
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.pool import StaticPool

    from server.api.deps import get_current_user
    from server.db.base import init_db

    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    await init_db(engine)
    factory = async_sessionmaker(engine, expire_on_commit=True)
    app = create_app(session_factory=factory, storage=LocalObjectStorage(tmp_path / "obj"))
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id="user-1")
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post("/api/v1/skills/uploads", files={"file": ("demo.zip", _zip_bytes(), "application/zip")})
            assert resp.status_code == 200
            assert resp.json()[0]["skill"]["name"] == "demo"
            assert (await c.get("/api/v1/skills")).json()[0]["name"] == "demo"
    finally:
        await engine.dispose()


# 坏 ZIP 整批 400 并指出问题;不存在的 skill 详情 404
async def test_upload_bad_zip_400_and_missing_skill_404(client):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("bad/SKILL.md", "---\nname: bad\n---\nno desc")
    resp = await client.post("/api/v1/skills/uploads", files={"file": ("b.zip", buf.getvalue(), "application/zip")})
    assert resp.status_code == 400 and "bad/SKILL.md" in resp.json()["detail"]
    assert (await client.get("/api/v1/skills/nope")).status_code == 404


# 文件接口返回已发布版本文本内容;草稿保存后 draft 源可见且已发布不变
async def test_files_and_draft_flow(client):
    skill_id = (await _upload(client)).json()[0]["skill"]["id"]
    files = (await client.get(f"/api/v1/skills/{skill_id}/files")).json()
    assert files["source"] == "version" and files["files"][0]["content"].endswith("do it")
    draft = (await client.post(f"/api/v1/skills/{skill_id}/draft")).json()
    saved = await client.put(
        f"/api/v1/skills/{skill_id}/draft/files/SKILL.md",
        json={"content": "---\nname: demo\ndescription: Demo.\n---\nnew body", "revision": draft["revision"]},
    )
    assert saved.status_code == 200
    draft_files = (await client.get(f"/api/v1/skills/{skill_id}/files", params={"draft": "true"})).json()
    assert draft_files["files"][0]["content"].endswith("new body")
    version_files = (await client.get(f"/api/v1/skills/{skill_id}/files")).json()
    assert version_files["files"][0]["content"].endswith("do it")


# 草稿 revision 冲突返回 409;发布后生成 v2 且草稿消失
async def test_revision_conflict_409_and_publish(client):
    skill_id = (await _upload(client)).json()[0]["skill"]["id"]
    draft = (await client.post(f"/api/v1/skills/{skill_id}/draft")).json()
    conflict = await client.put(
        f"/api/v1/skills/{skill_id}/draft/files/SKILL.md",
        json={"content": "x", "revision": 99},
    )
    assert conflict.status_code == 409 and "刷新" in conflict.json()["detail"]
    await client.put(
        f"/api/v1/skills/{skill_id}/draft/files/SKILL.md",
        json={"content": "---\nname: demo\ndescription: Demo.\n---\nv2", "revision": draft["revision"]},
    )
    published = await client.post(f"/api/v1/skills/{skill_id}/publish")
    assert published.status_code == 200 and published.json()["version_no"] == 2
    detail = (await client.get(f"/api/v1/skills/{skill_id}")).json()
    assert detail["draft"] is None and detail["latest_version"]["version_no"] == 2


# 旧页面发布及跨草稿代际保存/删除都要拒绝,即使新草稿也从 revision=1 开始。
async def test_stale_draft_requests_return_409(client):
    url = "/api/v1/skills/" + (await _upload(client)).json()[0]["skill"]["id"]
    old = (await client.post(f"{url}/draft")).json()
    params = {"draft_id": old["id"], "revision": 1}
    assert (await client.put(f"{url}/draft/files/a.txt", json={**params, "content": "a"})).status_code == 200
    stale = await client.post(f"{url}/publish", params=params)
    assert stale.status_code == 409 and "刷新" in stale.json()["detail"]
    assert (await client.post(f"{url}/publish")).status_code == 200
    assert (await client.post(f"{url}/draft")).json()["id"] != old["id"]
    assert (await client.delete(f"{url}/draft/files/a.txt", params=params)).status_code == 409
    assert (await client.put(f"{url}/draft/files/a.txt", json={**params, "content": "b"})).status_code == 409


# 导入新版后可明确放弃过期草稿;缺少条件、并发编辑或跨代旧请求均不能删除当前草稿。
async def test_discard_stale_draft_is_conditional(client):
    url = "/api/v1/skills/" + (await _upload(client)).json()[0]["skill"]["id"]
    draft = (await client.post(f"{url}/draft")).json()
    params = {"draft_id": draft["id"], "revision": draft["revision"]}
    latest = (await _upload(client, "latest")).json()[0]["version"]
    assert (await client.post(f"{url}/publish", params=params)).status_code == 409
    assert (await client.delete(f"{url}/draft")).status_code == 422
    await client.put(f"{url}/draft/files/a.txt", json={**params, "content": "a"})
    assert (await client.delete(f"{url}/draft", params=params)).status_code == 409
    assert (await client.delete(f"{url}/draft", params={**params, "revision": 2})).status_code == 204
    assert (await client.get(url)).json()["draft"] is None
    new = (await client.post(f"{url}/draft")).json()
    assert new["base_version_id"] == latest["id"]
    assert (await client.delete(f"{url}/draft", params=params)).status_code == 409


@pytest.mark.parametrize("truncated", [False, True])
# 上传中断或对象不完整时返回可重试的 503,不能泄漏底层错误或让已提交的文件发生变化。
async def test_draft_partial_upload_failure(client, monkeypatch, truncated):
    url = "/api/v1/skills/" + (await _upload(client)).json()[0]["skill"]["id"]
    await client.post(f"{url}/draft")
    before = (await client.get(f"{url}/files?draft=true")).json()
    put = LocalObjectStorage.put

    async def fail_after_put(self, key, data):
        if truncated:
            return await put(self, key, data[:-1])
        await put(self, key, data)
        raise StorageError("internal storage failure")

    monkeypatch.setattr(LocalObjectStorage, "put", fail_after_put)
    resp = await client.put(f"{url}/draft/files/SKILL.md", json={"revision": 1, "content": "bad"})
    assert resp.status_code == 503 and "重试" in resp.json()["detail"] and "internal" not in resp.text
    assert (await client.get(f"{url}/files?draft=true")).json() == before


# Agent 创建时绑定 skill 版本、PATCH 整表替换、详情回显;非法绑定 400
async def test_agent_binding_create_patch_and_echo(client):
    uploaded = (await _upload(client)).json()[0]
    skill_id, version_id = uploaded["skill"]["id"], uploaded["version"]["id"]
    created = await client.post("/api/v1/agents", json={"name": "bot", "skills": [{"skill_id": skill_id, "version_id": version_id}]})
    assert created.status_code == 201
    agent = created.json()
    assert agent["skills"][0]["name"] == "demo" and agent["skills"][0]["version_no"] == 1
    bad = await client.post("/api/v1/agents", json={"name": "bad", "skills": [{"skill_id": skill_id, "version_id": "nope"}]})
    assert bad.status_code == 400
    patched = await client.patch(f"/api/v1/agents/{agent['id']}", json={"skills": []})
    assert patched.json()["skills"] == []
    stale = await client.patch(f"/api/v1/agents/{agent['id']}", json={
        "name": "edited elsewhere", "expected_revision": agent["revision"],
        "skills": [{"skill_id": skill_id, "version_id": version_id}],
    })
    assert stale.status_code == 409 and "刷新" in stale.json()["detail"]
    detail = (await client.get(f"/api/v1/skills/{skill_id}")).json()
    assert detail["bindings"] == []


# Agent 回填正文失败不能只提交名称/绑定/目录的一部分,删除时两个侧表同事务清空。
async def test_agent_patch_is_atomic(client, tmp_path, monkeypatch):
    uploaded = (await _upload(client)).json()[0]
    binding = {"skill_id": uploaded["skill"]["id"], "version_id": uploaded["version"]["id"]}
    body = {"name": "bot", "agents_md": "old", "skills": [binding], "local_dirs": [str(tmp_path)]}
    created = await client.post("/api/v1/agents", json=body)
    assert created.status_code == 201
    agent = created.json()
    url = "/api/v1/agents/" + agent["id"]

    async def fail_read(*args):
        raise StorageError("read failed")

    with monkeypatch.context() as m:
        m.setattr(LocalObjectStorage, "get", fail_read)
        failed = await client.patch(url, json={"name": "changed", "skills": [], "local_dirs": []})
        assert failed.status_code == 503
    invalid = await client.patch(url, json={"name": "changed", "skills": [], "local_dirs": ["relative"]})
    assert invalid.status_code == 400
    assert (await client.get(url)).json() == agent
    assert (await client.delete(url)).status_code == 204
    assert (await client.get("/api/v1/skills/" + binding["skill_id"])).json()["bindings"] == []
