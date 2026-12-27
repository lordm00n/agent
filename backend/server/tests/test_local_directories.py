"""local/directories 模块与目录浏览 API 测试:绝对路径校验、去重规范化、只读列目录。"""

import os
from pathlib import Path

import httpx
import pytest

from server.api.app import create_app
from server.local.directories import list_directories, validate_local_dirs
from server.tests.helpers import auth_bypass


# validate_local_dirs:校验绝对路径存在,realpath 规范化并保序去重
def test_validate_local_dirs_normalizes_and_deduplicates(tmp_path):
    d1 = tmp_path / "alpha"
    d2 = tmp_path / "beta"
    d1.mkdir()
    d2.mkdir()
    link = tmp_path / "alpha-link"
    link.symlink_to(d1)

    result = validate_local_dirs([str(d1), str(d2), str(link), str(d1) + "/"])
    assert result == [os.path.realpath(str(d1)), os.path.realpath(str(d2))]


# validate_local_dirs:拒绝相对路径、~ 路径、不存在目录与普通文件,报错信息带具体路径
def test_validate_local_dirs_rejects_invalid_paths(tmp_path):
    f = tmp_path / "file.txt"
    f.write_text("hi")

    for bad in ("relative/dir", "~/projects", str(tmp_path / "missing"), str(f), "   "):
        with pytest.raises(ValueError) as exc_info:
            validate_local_dirs([bad])
        assert bad.strip() in str(exc_info.value) or "empty" in str(exc_info.value)


# list_directories:path 为空默认返回 Home,按名排序且默认隐藏点目录;show_hidden=True 时包含隐藏目录
def test_list_directories_default_home_and_hidden_toggle(tmp_path, monkeypatch):
    fake_home = tmp_path / "home"
    (fake_home / "zeta").mkdir(parents=True)
    (fake_home / "alpha").mkdir()
    (fake_home / ".secret").mkdir()
    (fake_home / "readme.md").write_text("not a dir")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))

    res = list_directories()
    assert res["current"] == os.path.realpath(str(fake_home))
    assert res["parent"] == os.path.realpath(str(tmp_path))
    assert [d["name"] for d in res["directories"]] == ["alpha", "zeta"]

    res_hidden = list_directories(show_hidden=True)
    assert [d["name"] for d in res_hidden["directories"]] == [".secret", "alpha", "zeta"]


# list_directories:根目录 parent 为 None;非绝对或不存在路径抛 ValueError
def test_list_directories_root_parent_and_validation(tmp_path):
    root_res = list_directories("/")
    assert root_res["current"] == "/"
    assert root_res["parent"] is None

    with pytest.raises(ValueError):
        list_directories("not/abs")
    with pytest.raises(ValueError):
        list_directories(str(tmp_path / "nope"))


# API GET /api/v1/local/directories:默认返回 Home,支持 path 与 show_hidden,非法路径返 400,未登录返 401
async def test_api_list_local_directories(session_factory, tmp_path, monkeypatch, patch_config):
    fake_home = tmp_path / "home"
    (fake_home / "repo-b").mkdir(parents=True)
    (fake_home / "repo-a").mkdir()
    (fake_home / ".hidden").mkdir()
    monkeypatch.setattr(Path, "home", staticmethod(lambda: fake_home))
    patch_config({"server": {"enable_local_mode": True}})

    app = create_app(session_factory=session_factory)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as anon:
        assert (await anon.get("/api/v1/local/directories")).status_code == 401

    await auth_bypass(app, session_factory)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/v1/local/directories")
        assert resp.status_code == 200
        body = resp.json()
        assert body["current"] == os.path.realpath(str(fake_home))
        assert [d["name"] for d in body["directories"]] == ["repo-a", "repo-b"]

        resp_hidden = await client.get(
            "/api/v1/local/directories", params={"path": str(fake_home), "show_hidden": "true"}
        )
        assert resp_hidden.status_code == 200
        assert [d["name"] for d in resp_hidden.json()["directories"]] == [".hidden", "repo-a", "repo-b"]

        bad = await client.get("/api/v1/local/directories", params={"path": "relative/path"})
        assert bad.status_code == 400
        missing = await client.get("/api/v1/local/directories", params={"path": str(tmp_path / "missing")})
        assert missing.status_code == 400
