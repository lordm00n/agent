"""OpenSandbox 的远端挂载参数、本地模拟开关和独立的 Local 入口。"""

from pathlib import Path
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from opensandbox import Sandbox

from server.agent.runner import RunBadRequest, RunManager
from server.api.app import create_app
from server.db import agents, sessions, tasks
from server.sandbox.manager import SandboxManager, SandboxUnavailable
from server.settings import load_settings
from server.tests.helpers import auth_bypass


@pytest.fixture(autouse=True)
def _real_defaults(monkeypatch):
    monkeypatch.delenv("SANDBOX_LOCAL_SIMULATION", raising=False)
    monkeypatch.delenv("ENABLE_LOCAL_MODE", raising=False)
    monkeypatch.setenv("OPEN_SANDBOX_DOMAIN", "localhost:8080")


@pytest.mark.parametrize("domain", [None, "  "])
# 未显式选择模拟时必须配置真实服务;允许 Local 项目也不能触发模拟。
def test_requires_opensandbox_by_default(monkeypatch, domain):
    monkeypatch.setenv("ENABLE_LOCAL_MODE", "true")
    if domain is None:
        monkeypatch.delenv("OPEN_SANDBOX_DOMAIN")
    else:
        monkeypatch.setenv("OPEN_SANDBOX_DOMAIN", domain)
    with pytest.raises(ValueError, match="OPEN_SANDBOX_DOMAIN"):
        load_settings()


@pytest.mark.parametrize("key", ["SANDBOX_HOST_ROOT", "SANDBOX_WORKSPACE_ROOT"])
# 挂载路径只做字符串校验,不能挂根目录或接受相对路径和父目录跳转。
def test_invalid_mount_paths(monkeypatch, key):
    for path in ("", "relative", "/", "//", "/data/../other", "/data:other", "/data\\other"):
        monkeypatch.setenv(key, path)
        with pytest.raises(ValueError, match=key):
            load_settings()


# Local 项目和沙箱模拟是两个独立的开关,默认都关。
def test_independent_local_switches(monkeypatch):
    settings = load_settings()
    assert settings.sandbox_host_root == "/data/opensandbox"
    assert not settings.sandbox_local_simulation and not settings.local_mode_enabled
    monkeypatch.setenv("ENABLE_LOCAL_MODE", "true")
    settings = load_settings()
    assert settings.local_mode_enabled and not settings.sandbox_local_simulation


@pytest.mark.parametrize("domain", ["", "localhost:8080"])
# 显式模拟优先于域名,仅写 WORKSPACE_ROOT 且既不调用 SDK 也不开启 Local 项目。
async def test_explicit_simulation(monkeypatch, tmp_path, session_factory, domain):
    monkeypatch.setenv("SANDBOX_LOCAL_SIMULATION", "true")
    monkeypatch.setenv("OPEN_SANDBOX_DOMAIN", domain)
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("SANDBOX_HOST_ROOT", str(tmp_path / "remote"))
    create = AsyncMock()
    monkeypatch.setattr(Sandbox, "create", create)
    settings = load_settings()
    assert not settings.local_mode_enabled
    rm = RunManager(session_factory, object(), settings=settings)
    handle = await rm._sandbox_manager.ensure("s1")
    await handle.workspace.write_text("note", "local")
    assert (tmp_path / ".sandbox-sessions/s1/note").read_text() == "local"
    assert not (tmp_path / "remote").exists()
    create.assert_not_called()


@pytest.mark.parametrize(("key", "value"), [
    ("SANDBOX_LOCAL_SIMULATION", "typo"), ("ENABLE_LOCAL_MODE", "typo"),
    ("SANDBOX_HANDLE_CACHE_SIZE", "0"), ("SANDBOX_HANDLE_IDLE_SECONDS", "0"),
    ("SANDBOX_HANDLE_CACHE_SIZE", "typo"), ("SANDBOX_HANDLE_IDLE_SECONDS", "typo"),
])
# 开关拼错或缓存上限无效要带配置名报错,不能静默按开发环境运行。
def test_invalid_settings_fail_closed(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match=key):
        load_settings()


@pytest.mark.parametrize("domain", ["localhost:8080", "sandbox.example:8080"])
# 本机和异机的真实服务均收到同一根与独立 subPath;Agent 不检查或创建远端路径,DB 仍用完整路径。
async def test_remote_mount_is_only_an_api_parameter(monkeypatch, tmp_path, session_factory, domain):
    root = tmp_path / "remote"
    monkeypatch.setenv("OPEN_SANDBOX_DOMAIN", domain)
    monkeypatch.setenv("SANDBOX_HOST_ROOT", str(root))
    monkeypatch.setenv("SANDBOX_WORKSPACE_ROOT", "/project")
    create = AsyncMock(side_effect=[AsyncMock(id="a"), AsyncMock(id="b")])
    monkeypatch.setattr(Sandbox, "create", create)
    stat = Path.stat

    def reject_remote_stat(path, *args, **kwargs):
        if path.is_relative_to(root):
            pytest.fail("Agent 不应探测 OpenSandbox 的文件系统")
        return stat(path, *args, **kwargs)

    with monkeypatch.context() as guard:
        guard.setattr(Path, "stat", reject_remote_stat)
        rm = RunManager(session_factory, object(), settings=load_settings(), workspace_root=str(tmp_path))
        for sid in ("s1", "s2"):
            handle = await rm._sandbox_manager.ensure(sid)
            [volume] = create.await_args.kwargs["volumes"]
            assert create.await_args.kwargs["connection_config"].domain == domain
            assert volume.host.path == str(root)
            assert volume.sub_path == f"sessions/{sid}"
            assert volume.mount_path == handle.workspace.root == "/project"
            assert handle.host_path == str(root / "sessions" / sid)
        await rm.shutdown()
    assert create.await_count == 2
    assert not root.exists() and not (tmp_path / ".sandbox-sessions").exists()


# 非法会话 ID 在发送挂载请求前就应被拒绝,防止挂载父目录或其他会话。
async def test_reject_unsafe_mount(monkeypatch, tmp_path):
    monkeypatch.setenv("SANDBOX_HOST_ROOT", str(tmp_path))
    manager = SandboxManager(load_settings())
    create = AsyncMock()
    monkeypatch.setattr(Sandbox, "create", create)
    for sid in ("", ".", "..", "../other", "s1/other", "s1\\other", "s1\x00"):
        with pytest.raises(SandboxUnavailable):
            await manager.ensure(sid)
    create.assert_not_called()


@pytest.mark.parametrize("stage", ["config", "create"])
# 沙箱配置/创建异常应给用户可行动的提示,不回传 SDK 报错细节,也不创建本地模拟目录。
async def test_sandbox_setup_error_is_actionable(monkeypatch, tmp_path, session_factory, stage):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    monkeypatch.setenv("SANDBOX_HOST_ROOT", str(tmp_path / "remote"))
    app = create_app(session_factory=session_factory, llm=object())
    await auth_bypass(app, session_factory)
    if stage == "config":
        monkeypatch.setattr("opensandbox.config.ConnectionConfig", Mock(side_effect=ValueError("internal detail")))
    else:
        monkeypatch.setattr(Sandbox, "create", AsyncMock(side_effect=OSError("internal detail")))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        agent = (await client.post("/api/v1/agents", json={"name": "bot"})).json()
        result = await client.post(f"/api/v1/agents/{agent['id']}/runs", json={"content": "q"})
        assert result.status_code == 503
        assert "管理员" in result.json()["detail"] and "internal detail" not in result.text
        assert (await client.get("/api/v1/sessions")).json() == []
        assert not (tmp_path / ".sandbox-sessions").exists() and not (tmp_path / "remote").exists()


# 禁用后浏览和 Agent 新建/更新均在触盘前被拒,仍能保存非本地配置和清空旧目录。
async def test_local_api_and_agent_directories_disabled(tmp_path, session_factory):
    app = create_app(session_factory=session_factory, llm=object())
    await auth_bypass(app, session_factory)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        url = "/api/v1/agents"
        agent = (await client.post(url, json={"name": "bot"})).json()
        patch = f"{url}/{agent['id']}"
        dirs = {"local_dirs": [str(tmp_path / "private")]}
        for response in (
            await client.get("/api/v1/local/directories", params={"path": dirs["local_dirs"][0]}),
            await client.post(url, json={"name": "other", **dirs}),
            await client.patch(patch, json={"name": "changed", **dirs}),
        ):
            assert response.status_code == 403
            assert "Local" in response.json()["detail"] and "管理员" in response.json()["detail"]
            assert "private" not in response.text
        assert (await client.get(patch)).json()["name"] == "bot"
        async with session_factory() as s:
            await agents.replace_local_dirs(s, agent["id"], dirs["local_dirs"])
        assert (await client.patch(patch, json={"name": "edited", **dirs})).status_code == 200
        assert (await client.patch(patch, json={"local_dirs": []})).status_code == 200


# 新建、以默认模式续聊旧 Local 会话及后台唤醒均被拒;保留历史和未投递结果。
async def test_local_session_and_wakeup_disabled(tmp_path, session_factory):
    app = create_app(session_factory=session_factory, llm=object())
    user = await auth_bypass(app, session_factory)
    async with session_factory() as s:
        agent = await agents.create_agent(s, "bot")
        sess, run = await sessions.create_session_and_run(
            s, user_id=user.id, agent_id=agent.id, title="old", prompt="q", initial_messages=[],
            mode="local", workspace_dir=str(tmp_path / "private"),
        )
        await sessions.finish_run(s, run.id, "completed")
        task = await tasks.create_task(
            s, session_id=sess.id, user_id=user.id, agent_id=agent.id, origin_run_id=run.id,
            tool_call_id="c", tool_name="bash", args={},
        )
        await tasks.finish_task(s, task.id, status="completed", result="{}")
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        for body in ({"mode": "local"}, {"session_id": sess.id}):
            response = await client.post(f"/api/v1/agents/{agent.id}/runs", json={"content": "q", **body})
            assert response.status_code == 400
            assert "Local" in response.json()["detail"] and "沙箱" in response.json()["detail"]
            assert "private" not in response.text
        assert (await client.get(f"/api/v1/sessions/{sess.id}")).status_code == 200
    with pytest.raises(RunBadRequest, match="Local"):
        await app.state.run_manager.start_wakeup_run(sess.id)
    async with session_factory() as s:
        assert len(await sessions.list_runs(s, sess.id)) == 1
        assert not (await tasks.get_task(s, task.id)).notice_delivered
