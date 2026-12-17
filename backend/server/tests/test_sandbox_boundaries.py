"""多实例沙箱配置、共享目录和 Local 入口。所有挂载均用临时目录模拟。"""

from dataclasses import replace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from opensandbox import Sandbox

from server.agent.runner import RunBadRequest
from server.api.app import create_app
from server.db import agents, sessions, tasks
from server.sandbox.manager import SandboxManager, SandboxUnavailable
from server.settings import load_settings
from server.tests.helpers import auth_bypass


def _multi(monkeypatch, root):
    monkeypatch.setenv("MULTI_INSTANCE", "true")
    monkeypatch.setenv("OPEN_SANDBOX_DOMAIN", "sandbox.example")
    monkeypatch.setenv("SANDBOX_HOST_ROOT", str(root))
    return load_settings()


@pytest.mark.parametrize("domain", ["", "  "])
# 多实例缺少真实沙箱域名时启动即失败,不能降级为本地模拟。
def test_multi_requires_opensandbox(monkeypatch, domain):
    monkeypatch.setenv("MULTI_INSTANCE", "1")
    monkeypatch.setenv("OPEN_SANDBOX_DOMAIN", domain)
    with pytest.raises(ValueError, match="OPEN_SANDBOX_DOMAIN"):
        load_settings()


# 多实例必须显式指定已存在的可写绝对目录,不替部署者创建挂载根。
def test_multi_requires_shared_root(monkeypatch, tmp_path):
    missing = tmp_path / "missing"
    file = tmp_path / "file"
    file.touch()
    for root in ("", "relative", "/", missing, file):
        with pytest.raises(ValueError, match="SANDBOX_HOST_ROOT"):
            _multi(monkeypatch, root)
    assert not missing.exists()
    (tmp_path / "sessions").symlink_to(tmp_path, target_is_directory=True)
    with pytest.raises(ValueError, match="SANDBOX_HOST_ROOT"):
        _multi(monkeypatch, tmp_path)
    (tmp_path / "sessions").unlink()
    monkeypatch.setattr("tempfile.TemporaryDirectory", Mock(side_effect=PermissionError()))
    with pytest.raises(ValueError, match="SANDBOX_HOST_ROOT"):
        _multi(monkeypatch, tmp_path)


# 单机仍可开发,多实例默认禁 Local,显式配置可以覆盖两种默认值。
def test_local_mode_defaults_and_overrides(monkeypatch, tmp_path):
    assert load_settings().local_mode_enabled is True
    monkeypatch.setenv("ENABLE_LOCAL_MODE", "false")
    assert load_settings().local_mode_enabled is False
    monkeypatch.delenv("ENABLE_LOCAL_MODE")
    assert _multi(monkeypatch, tmp_path).local_mode_enabled is False
    monkeypatch.setenv("ENABLE_LOCAL_MODE", "true")
    assert load_settings().local_mode_enabled is True
    with pytest.raises(ValueError, match="OPEN_SANDBOX_DOMAIN"):
        replace(load_settings(), open_sandbox_domain="")


@pytest.mark.parametrize(("key", "value"), [
    ("MULTI_INSTANCE", "typo"), ("ENABLE_LOCAL_MODE", "typo"),
    ("SANDBOX_HANDLE_CACHE_SIZE", "0"), ("SANDBOX_HANDLE_IDLE_SECONDS", "0"),
    ("SANDBOX_HANDLE_CACHE_SIZE", "typo"), ("SANDBOX_HANDLE_IDLE_SECONDS", "typo"),
])
# 开关拼错或缓存上限无效要带配置名报错,不能静默按开发环境运行。
def test_invalid_settings_fail_closed(monkeypatch, key, value):
    monkeypatch.setenv(key, value)
    with pytest.raises(ValueError, match=key):
        load_settings()


# 真实 SDK 调用只传当前会话的子目录,共享根消失后禁止重新创建或回退本地。
async def test_only_mount_session_and_never_recreate_root(monkeypatch, tmp_path):
    root = tmp_path / "shared"
    root.mkdir()
    manager = SandboxManager(_multi(monkeypatch, root))
    create = AsyncMock(return_value=AsyncMock(id="remote"))
    monkeypatch.setattr(Sandbox, "create", create)
    await manager.ensure("s1")
    [volume] = create.await_args.kwargs["volumes"]
    assert volume.host.path == str(root / "sessions/s1")
    assert (root / "sessions/s1").is_dir()
    root.rename(tmp_path / "gone")
    with pytest.raises(SandboxUnavailable, match="共享"):
        await manager.ensure("s2")
    assert not root.exists()
    root.mkdir()
    with pytest.raises(SandboxUnavailable, match="共享"):
        await manager.ensure("s1")
    assert not (root / "sessions").exists()
    create.assert_awaited_once()


# 空会话 ID 和符号链接都不能把父目录或其他会话当作挂载源。
async def test_reject_unsafe_mount(monkeypatch, tmp_path):
    manager = SandboxManager(_multi(monkeypatch, tmp_path))
    create = AsyncMock()
    monkeypatch.setattr(Sandbox, "create", create)
    (tmp_path / "sessions").mkdir()
    (tmp_path / "sessions/s1").symlink_to(tmp_path, target_is_directory=True)
    for sid in ("", "s1"):
        with pytest.raises(SandboxUnavailable):
            await manager.ensure(sid)
    create.assert_not_called()


# 沙箱配置/连接异常应给用户可行动的提示,不回传 SDK 报错细节,也不创建本地模拟目录。
async def test_sandbox_setup_error_is_actionable(monkeypatch, tmp_path, session_factory):
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    app = create_app(settings=_multi(monkeypatch, tmp_path), session_factory=session_factory, llm=object())
    await auth_bypass(app, session_factory)
    monkeypatch.setattr("opensandbox.config.ConnectionConfig", Mock(side_effect=ValueError("internal detail")))
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        agent = (await client.post("/api/v1/agents", json={"name": "bot"})).json()
        result = await client.post(f"/api/v1/agents/{agent['id']}/runs", json={"content": "q"})
        assert result.status_code == 503
        assert "管理员" in result.json()["detail"] and "internal detail" not in result.text
        assert (await client.get("/api/v1/sessions")).json() == []
        assert not (tmp_path / ".sandbox-sessions").exists()


# 禁用后浏览和 Agent 新建/更新均在触盘前被拒,仍能保存非本地配置和清空旧目录。
async def test_local_api_and_agent_directories_disabled(monkeypatch, tmp_path, session_factory):
    monkeypatch.setenv("ENABLE_LOCAL_MODE", "false")
    monkeypatch.setenv("WORKSPACE_ROOT", str(tmp_path))
    app = create_app(settings=load_settings(), session_factory=session_factory, llm=object())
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
        result = await client.post(f"{patch}/runs", json={"content": "q"})
        assert result.status_code == 503 and "OpenSandbox" in result.json()["detail"]
        assert not (tmp_path / ".sandbox-sessions").exists()


# 新建、以默认模式续聊旧 Local 会话及后台唤醒均被拒;保留历史和未投递结果。
async def test_local_session_and_wakeup_disabled(monkeypatch, tmp_path, session_factory):
    app = create_app(settings=_multi(monkeypatch, tmp_path), session_factory=session_factory, llm=object())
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
