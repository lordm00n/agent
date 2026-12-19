"""sandbox 模块:路径围栏、本地后端往返、manager 只挂 session 子目录、SDK 适配映射。"""

import pytest

from server.sandbox.manager import SandboxHandle, SandboxManager, SandboxUnavailable, local_sandbox_manager
from server.sandbox.workspace import LocalWorkspaceBackend, OpenSandboxBackend, SandboxWorkspace
from server.settings import Settings


def _settings(tmp_path):
    return Settings(
        api_key="k", base_url=None, model="m", workspace_root=str(tmp_path),
        database_url="sqlite+aiosqlite://", jwt_secret="s", redis_url="redis://x",
        token_ttl_secs=7200, sandbox_local_simulation=True, sandbox_host_root=str(tmp_path / "opensandbox"),
    )


def _ws(tmp_path):
    return SandboxWorkspace(LocalWorkspaceBackend(tmp_path / "ws"), root="/workspace")


# 路径围栏:相对路径拼到 /workspace,根内绝对路径保留,逃逸路径被拒
def test_workspace_resolve_confines_to_root(tmp_path):
    ws = _ws(tmp_path)
    assert ws.resolve("a/b.txt") == "/workspace/a/b.txt"
    assert ws.resolve("/workspace/a.txt") == "/workspace/a.txt"
    with pytest.raises(ValueError):
        ws.resolve("../escape.txt")
    with pytest.raises(ValueError):
        ws.resolve("/etc/passwd")


# 本地后端往返:write→read→list→move→delete 全链路,内容与逻辑路径一致
async def test_local_workspace_roundtrip(tmp_path):
    ws = _ws(tmp_path)
    await ws.write_text("a/b.txt", "hello")
    assert await ws.read_text("/workspace/a/b.txt") == "hello"
    assert await ws.list_files(".") == ["a/b.txt"]
    await ws.move("a/b.txt", "c.txt")
    assert await ws.read_text("c.txt") == "hello"
    await ws.delete_dir("a")
    assert await ws.exists("a/b.txt") is False


# bash 在工作区根执行:命令能看到刚写的文件,exit_code 透传
async def test_local_workspace_bash_runs_in_root(tmp_path):
    ws = _ws(tmp_path)
    await ws.write_text("f.txt", "hi")
    code, out = await ws.run("cat f.txt && exit 3", 10)
    assert code == 3 and "hi" in out


# manager 主机路径:只落在 sessions/<session_id> 子目录,session_id 逃逸被拒
def test_manager_host_path_is_session_subdir(tmp_path):
    manager = SandboxManager(_settings(tmp_path))
    assert manager.host_path_for("sess-1") == str(tmp_path / "opensandbox" / "sessions" / "sess-1")
    with pytest.raises(SandboxUnavailable):
        manager.host_path_for("../evil")


# 两 session 隔离:同名文件互不可见(本地模拟挂载与真实挂载同语义)
async def test_local_manager_isolates_sessions(tmp_path):
    manager = local_sandbox_manager(_settings(tmp_path), str(tmp_path / "mounts"))
    a = await manager.ensure("s-a", "u1", "ag1")
    b = await manager.ensure("s-b", "u1", "ag1")
    await a.workspace.write_text("note.txt", "for-a")
    assert await b.workspace.exists("note.txt") is False
    # 沙箱重建(新 manager 同目录)后文件仍在:工作区长期保留
    manager2 = local_sandbox_manager(_settings(tmp_path), str(tmp_path / "mounts"))
    a2 = await manager2.ensure("s-a", "u1", "ag1")
    assert await a2.workspace.read_text("note.txt") == "for-a"


# 本地后台进程:start→status→interrupt/自然结束,输出尾与 endpoint 可取(codemode 桥依赖)
async def test_local_background_process_lifecycle(tmp_path):
    import asyncio as _asyncio

    ws = _ws(tmp_path)
    handle = await ws.start_background("python3 -c 'import time; print(4242, flush=True); time.sleep(30)'")
    try:
        assert (await ws.background_status(handle))["running"] is True
        assert (await ws.endpoint(4321)).url == "ws://127.0.0.1:4321"
        for _ in range(100):  # 等子进程真正打印出来再中断,避免杀在解释器启动前
            if "4242" in await ws.background_output_tail(handle):
                break
            await _asyncio.sleep(0.05)
    finally:
        await ws.interrupt_background(handle)
        for _ in range(50):
            if not (await ws.background_status(handle))["running"]:
                break
            await _asyncio.sleep(0.05)
    assert (await ws.background_status(handle))["running"] is False
    assert "4242" in await ws.background_output_tail(handle)


# OpenSandbox 后台适配:background run/status/logs/interrupt/endpoint 映射到 SDK
async def test_opensandbox_background_maps_sdk(tmp_path):
    calls = {}

    class FakeCommands:
        async def run(self, command, opts=None):
            calls["background"] = opts.background
            class Exec:
                id = "exec-1"
            return Exec()
        async def get_command_status(self, exec_id):
            class St:
                running = False
                exit_code = 0
            return St()
        async def get_background_command_logs(self, exec_id, cursor=None):
            class Logs:
                content = "runner log line"
            return Logs()
        async def interrupt(self, exec_id):
            calls["interrupted"] = exec_id

    class FakeSandbox:
        files = None
        commands = FakeCommands()
        async def get_endpoint(self, port):
            class Ep:
                endpoint = "sandbox.internal:9999"
                headers = {"X-Route": "r1"}
            return Ep()

    ws = SandboxWorkspace(OpenSandboxBackend(FakeSandbox()))
    handle = await ws.start_background("python3 runner.py")
    assert calls["background"] is True
    assert await ws.background_status(handle) == {"running": False, "exit_code": 0}
    assert "runner log" in await ws.background_output_tail(handle)
    ep = await ws.endpoint(9999)
    assert ep.url == "ws://sandbox.internal:9999" and ep.headers == {"X-Route": "r1"}
    await ws.interrupt_background(handle)
    assert calls["interrupted"] == "exec-1"


# OpenSandbox 适配:fake SDK 的 files/commands 被正确映射,exit_code 与合并输出透传
async def test_opensandbox_backend_maps_sdk(tmp_path):
    class FakeFiles:
        def __init__(self):
            self.store = {}
        async def read_bytes(self, path):
            return self.store[path]
        async def write_file(self, path, data):
            self.store[path] = data if isinstance(data, bytes) else data.encode()
        async def delete_files(self, paths):
            for p in paths:
                self.store.pop(p, None)
        async def delete_directories(self, paths):
            pass
        async def create_directories(self, entries):
            pass
        async def move_files(self, entries):
            for e in entries:
                self.store[e.dest] = self.store.pop(e.src)
        async def get_file_info(self, paths):
            return {p: object() for p in paths if p in self.store}

    class FakeCommands:
        async def run(self, command, opts=None):
            class Msg:
                def __init__(self, t): self.text = t
            class Logs:
                stdout = [Msg("out")]
                stderr = [Msg("err")]
            class Exec:
                logs = Logs()
                exit_code = 7
                error = None
            return Exec()

    class FakeSandbox:
        files = FakeFiles()
        commands = FakeCommands()

    backend = OpenSandboxBackend(FakeSandbox())
    ws = SandboxWorkspace(backend)
    await ws.write_bytes("x.bin", b"\x00\x01")
    assert await ws.read_bytes("x.bin") == b"\x00\x01"
    code, out = await ws.run("whatever", 5)
    assert code == 7 and out == "out\nerr"


# OpenSandbox 多行 stdout:execd 按行发不带换行的 OutputMessage,list_files 与 scan_workspace_catalog 必须正确切分出每个 SKILL.md
async def test_opensandbox_multiline_stdout_and_skill_scan():
    from server.skills.loader import scan_workspace_catalog

    skill_md = b"---\nname: demo\ndescription: Demo skill.\n---\nbody"

    class FakeFiles:
        async def read_bytes(self, path):
            if path == "/workspace/.agents/skills/demo/SKILL.md":
                return skill_md
            raise FileNotFoundError(path)

    class FakeCommands:
        async def run(self, command, opts=None):
            class Msg:
                def __init__(self, t): self.text = t
            class Logs:
                stdout = [
                    Msg("/workspace/.agents/skills/.managed-skills.json"),
                    Msg("/workspace/.agents/skills/demo/SKILL.md"),
                    Msg("/workspace/.agents/skills/demo/README.md"),
                ]
                stderr = []
            class Exec:
                logs = Logs()
                exit_code = 0
                error = None
            return Exec()

    class FakeSandbox:
        files = FakeFiles()
        commands = FakeCommands()

    ws = SandboxWorkspace(OpenSandboxBackend(FakeSandbox()))
    assert await ws.list_files(".agents/skills") == [
        ".agents/skills/.managed-skills.json",
        ".agents/skills/demo/README.md",
        ".agents/skills/demo/SKILL.md",
    ]
    catalog = await scan_workspace_catalog(ws)
    assert [(s.name, s.description) for s in catalog.skills] == [("demo", "Demo skill.")]


# OpenSandbox exists:走 test -e 命令而不调 get_file_info,避免文件不存在时 SDK 刷 404 ERROR 日志
async def test_opensandbox_exists_uses_test_command():
    existing = {"/workspace/AGENTS.md"}
    ran = []

    class FakeFiles:
        async def get_file_info(self, paths):
            raise AssertionError("exists() must not call get_file_info")

    class FakeCommands:
        async def run(self, command, opts=None):
            ran.append(command)
            class Logs:
                stdout = []
                stderr = []
            class Exec:
                logs = Logs()
                exit_code = 0 if any(p in command for p in existing) else 1
                error = None
            return Exec()

    class FakeSandbox:
        files = FakeFiles()
        commands = FakeCommands()

    ws = SandboxWorkspace(OpenSandboxBackend(FakeSandbox()))
    assert await ws.exists("AGENTS.md") is True
    assert await ws.exists("missing.md") is False
    assert ran == ["test -e /workspace/AGENTS.md", "test -e /workspace/missing.md"]


# 缓存健康检查:健康时复用缓存;不健康或检查异常时驱逐缓存、关闭旧句柄并跳过失效 id 重建
async def test_manager_ensure_recreates_unhealthy_cached_sandbox(tmp_path):
    created = []
    closed = []

    class FakeSandbox:
        def __init__(self, sid, healthy=True):
            self.id = sid
            self.healthy = healthy
        async def is_healthy(self):
            if isinstance(self.healthy, Exception):
                raise self.healthy
            return self.healthy
        async def close(self):
            closed.append(self.id)

    async def factory(session_id, host_path, provider_id, metadata):
        idx = len(created) + 1
        created.append(provider_id)
        sb = FakeSandbox(f"sb-{idx}", healthy=True)
        return SandboxHandle(session_id=session_id, provider_sandbox_id=sb.id, host_path=host_path, workspace=_ws(tmp_path), sandbox=sb)

    manager = SandboxManager(_settings(tmp_path), sandbox_factory=factory)
    h1 = await manager.ensure("s1", provider_sandbox_id=None)
    assert await manager.ensure("s1", provider_sandbox_id="sb-1") is h1
    assert len(created) == 1

    # 模拟容器被外部销毁:健康检查失败 → 驱逐缓存并重建,不再传已确认失效的 sb-1
    h1.sandbox.healthy = False
    h2 = await manager.ensure("s1", provider_sandbox_id="sb-1")
    assert h2.provider_sandbox_id == "sb-2"
    assert closed == ["sb-1"]
    assert created == [None, None]

    # 模拟健康检查抛异常:同样视为不健康并重建
    h2.sandbox.healthy = RuntimeError("connection refused")
    h3 = await manager.ensure("s1", provider_sandbox_id="sb-2")
    assert h3.provider_sandbox_id == "sb-3"
    assert closed == ["sb-1", "sb-2"]

