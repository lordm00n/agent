"""SandboxWorkspace:工具与 skills 同步唯一可用的工作区窄接口。

路径契约:一切路径以 workspace 根(/workspace)为界,相对路径拼到根下,
规范化后逃出根目录的一律拒绝 —— 这是与旧本地工具 `..` 放行决定的分界
(opensandbox-skills spec §3:旧 path.py 的无拦截设计到此终止)。
后端(backend)可插拔:OpenSandbox execd 实现与本地目录实现(测试用),
上层逻辑(read/write/edit/bash/skill/sync)只依赖本类。
"""

import asyncio
import os
import posixpath
import shlex
import shutil
import signal
from dataclasses import dataclass, field
from itertools import batched
from pathlib import Path
from typing import Literal, Protocol

WorkspaceMode = Literal["sandbox", "local"]


class Workspace(Protocol):
    mode: WorkspaceMode
    root: str

    def resolve(self, path: str) -> str: ...
    def scratch_dir(self, name: str) -> str: ...
    async def read_bytes(self, path: str) -> bytes: ...
    async def read_text(self, path: str) -> str: ...
    async def write_bytes(self, path: str, data: bytes) -> None: ...
    async def write_text(self, path: str, content: str) -> None: ...
    async def delete_file(self, path: str) -> None: ...
    async def delete_dir(self, path: str) -> None: ...
    async def create_dir(self, path: str) -> None: ...
    async def move(self, src: str, dst: str) -> None: ...
    async def list_files(self, path: str = ".") -> list[str]: ...
    async def exists(self, path: str) -> bool: ...
    async def run(self, command: str, timeout_seconds: float = 30) -> tuple[int | None, str]: ...
    async def start_background(self, command: str) -> "BackgroundHandle": ...
    async def background_status(self, handle: "BackgroundHandle") -> dict: ...
    async def background_output_tail(self, handle: "BackgroundHandle", limit: int = 4000) -> str: ...
    async def interrupt_background(self, handle: "BackgroundHandle") -> None: ...
    async def endpoint(self, port: int) -> "EndpointInfo": ...


@dataclass
class BackgroundHandle:
    """后台进程句柄:ref 是后端私有引用(本地 subprocess / OpenSandbox execution id),不外泄 SDK 类型。"""

    id: str
    ref: object = None


@dataclass
class EndpointInfo:
    url: str
    headers: dict = field(default_factory=dict)


class WorkspaceBackend(Protocol):
    async def read_bytes(self, path: str) -> bytes: ...
    async def write_bytes(self, path: str, data: bytes) -> None: ...
    async def write_files(self, files: dict[str, bytes]) -> None: ...
    async def existing(self, paths: list[str]) -> set[str]: ...
    async def delete_file(self, path: str) -> None: ...
    async def delete_dir(self, path: str) -> None: ...
    async def create_dir(self, path: str) -> None: ...
    async def move(self, src: str, dst: str) -> None: ...
    async def list_files(self, path: str) -> list[str]: ...
    async def exists(self, path: str) -> bool: ...
    async def run(self, command: str, timeout_seconds: float) -> tuple[int | None, str]: ...
    async def start_background(self, command: str) -> BackgroundHandle: ...
    async def background_status(self, handle: BackgroundHandle) -> dict: ...
    async def background_output_tail(self, handle: BackgroundHandle) -> str: ...
    async def interrupt_background(self, handle: BackgroundHandle) -> None: ...
    async def endpoint(self, port: int) -> EndpointInfo: ...


class SandboxWorkspace:
    mode: WorkspaceMode = "sandbox"

    def __init__(self, backend: WorkspaceBackend, root: str = "/workspace"):
        self._backend = backend
        self.root = root.rstrip("/") or "/"

    def scratch_dir(self, name: str) -> str:
        return f".codemode/{name}"

    # --- 路径围栏 ---
    def resolve(self, path: str) -> str:
        """相对路径拼到根下;绝对路径必须已在根内;规范化后逃逸 → ValueError。"""
        if not path:
            raise ValueError("path must not be empty")
        candidate = path if path.startswith("/") else f"{self.root}/{path}"
        normalized = posixpath.normpath(candidate)
        if normalized != self.root and not normalized.startswith(self.root + "/"):
            raise ValueError(f"path escapes workspace root: {path}")
        return normalized

    def relative(self, path: str) -> str:
        resolved = self.resolve(path)
        return resolved[len(self.root):].lstrip("/")

    # --- 文件操作(参数均为未规范化路径,内部 resolve) ---
    async def read_bytes(self, path: str) -> bytes:
        return await self._backend.read_bytes(self.resolve(path))

    async def read_text(self, path: str) -> str:
        return (await self.read_bytes(path)).decode("utf-8", errors="replace")

    async def write_bytes(self, path: str, data: bytes) -> None:
        resolved = self.resolve(path)
        parent = posixpath.dirname(resolved)
        if parent:
            await self._backend.create_dir(parent)
        await self._backend.write_bytes(resolved, data)

    async def write_text(self, path: str, content: str) -> None:
        await self.write_bytes(path, content.encode("utf-8"))

    async def write_files(self, files: dict[str, bytes]) -> None:
        """先检查整批路径,再让后端一次创建父目录、上传。"""
        await self._backend.write_files({self.resolve(p): data for p, data in files.items()})

    async def existing(self, *paths: str) -> set[str]:
        resolved = {p: self.resolve(p) for p in paths}
        found = await self._backend.existing(list(resolved.values()))
        return {p for p, absolute in resolved.items() if absolute in found}

    async def delete_file(self, path: str) -> None:
        await self._backend.delete_file(self.resolve(path))

    async def delete_dir(self, path: str) -> None:
        resolved = self.resolve(path)
        if resolved == self.root:
            raise ValueError("refusing to delete workspace root")
        await self._backend.delete_dir(resolved)

    async def create_dir(self, path: str) -> None:
        await self._backend.create_dir(self.resolve(path))

    async def move(self, src: str, dst: str) -> None:
        src_resolved, dst_resolved = self.resolve(src), self.resolve(dst)
        parent = posixpath.dirname(dst_resolved)
        if parent and parent != posixpath.dirname(src_resolved):
            await self._backend.create_dir(parent)
        await self._backend.move(src_resolved, dst_resolved)

    async def list_files(self, path: str = ".") -> list[str]:
        """递归列出文件,返回相对 workspace 根的路径(正斜杠)。"""
        resolved = self.resolve(path)
        paths = await self._backend.list_files(resolved)
        out = []
        for p in paths:
            normalized = posixpath.normpath(p)
            if normalized.startswith(self.root + "/"):
                out.append(normalized[len(self.root) + 1:])
        return sorted(out)

    async def exists(self, path: str) -> bool:
        return await self._backend.exists(self.resolve(path))

    async def run(self, command: str, timeout_seconds: float = 30) -> tuple[int | None, str]:
        return await self._backend.run(command, timeout_seconds)

    # --- 后台进程与端口连通(codemode 桥用) ---
    async def start_background(self, command: str) -> BackgroundHandle:
        return await self._backend.start_background(command)

    async def background_status(self, handle: BackgroundHandle) -> dict:
        return await self._backend.background_status(handle)

    async def background_output_tail(self, handle: BackgroundHandle, limit: int = 4000) -> str:
        return await self._backend.background_output_tail(handle, limit)

    async def interrupt_background(self, handle: BackgroundHandle) -> None:
        await self._backend.interrupt_background(handle)

    async def endpoint(self, port: int) -> EndpointInfo:
        return await self._backend.endpoint(port)


def _kill_process_group(proc) -> None:
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except Exception:
        proc.kill()


class LocalWorkspaceBackend:
    """本地目录后端:把 workspace 根映射到宿主机一个目录(仅测试/模拟挂载)。"""

    def __init__(self, root: str | Path, workspace_root: str = "/workspace"):
        self._root = Path(root)
        self._ws_root = workspace_root.rstrip("/") or "/"
        self._root.mkdir(parents=True, exist_ok=True)
        self._bg: dict[str, dict] = {}
        self._bg_seq = 0

    def _map(self, logical: str) -> Path:
        rel = logical[len(self._ws_root):].lstrip("/") if logical.startswith(self._ws_root) else logical.lstrip("/")
        path = (self._root / rel).resolve()
        root = self._root.resolve()
        if root != path and root not in path.parents:
            raise ValueError(f"path escapes workspace root: {logical}")
        return path

    async def read_bytes(self, path: str) -> bytes:
        return await asyncio.to_thread(lambda: self._map(path).read_bytes())

    async def write_bytes(self, path: str, data: bytes) -> None:
        def _write():
            target = self._map(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
        await asyncio.to_thread(_write)

    async def write_files(self, files: dict[str, bytes]) -> None:
        for path, data in files.items():
            await self.write_bytes(path, data)

    async def existing(self, paths: list[str]) -> set[str]:
        return await asyncio.to_thread(lambda: {p for p in paths if self._map(p).exists()})

    async def delete_file(self, path: str) -> None:
        def _delete():
            target = self._map(path)
            if target.is_file():
                target.unlink()
        await asyncio.to_thread(_delete)

    async def delete_dir(self, path: str) -> None:
        await asyncio.to_thread(lambda: shutil.rmtree(self._map(path), ignore_errors=True))

    async def create_dir(self, path: str) -> None:
        await asyncio.to_thread(lambda: self._map(path).mkdir(parents=True, exist_ok=True))

    async def move(self, src: str, dst: str) -> None:
        def _move():
            target = self._map(dst)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(self._map(src)), str(target))
        await asyncio.to_thread(_move)

    async def list_files(self, path: str) -> list[str]:
        def _list():
            base = self._map(path)
            if not base.exists():
                return []
            if base.is_file():
                return [path]
            root = self._root.resolve()
            return [
                f"{self._ws_root}/" + str(p.relative_to(root)).replace("\\", "/")
                for p in sorted(base.rglob("*")) if p.is_file()
            ]
        return await asyncio.to_thread(_list)

    async def exists(self, path: str) -> bool:
        return await asyncio.to_thread(lambda: self._map(path).exists())

    async def run(self, command: str, timeout_seconds: float) -> tuple[int | None, str]:
        proc = await asyncio.create_subprocess_shell(
            command, cwd=str(self._root),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        try:
            out, _ = await asyncio.wait_for(proc.communicate(), timeout_seconds)
            return proc.returncode, out.decode("utf-8", errors="replace")
        except asyncio.CancelledError:
            _kill_process_group(proc)
            try:
                await proc.wait()
            except BaseException:
                pass
            raise
        except asyncio.TimeoutError:
            _kill_process_group(proc)
            out, _ = await proc.communicate()
            text = out.decode("utf-8", errors="replace")
            return proc.returncode, text + f"\n[command timed out after {timeout_seconds}s and was killed]"

    async def start_background(self, command: str) -> BackgroundHandle:
        proc = await asyncio.create_subprocess_shell(
            command, cwd=str(self._root),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
        )
        self._bg_seq += 1
        entry = {"proc": proc, "chunks": []}

        async def _drain():
            # 持续读出避免管道写满阻塞子进程;只留尾部供启动失败诊断
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    return
                entry["chunks"].append(chunk)
                if sum(len(c) for c in entry["chunks"]) > 65536:
                    entry["chunks"] = entry["chunks"][-8:]

        entry["task"] = asyncio.create_task(_drain())
        handle = BackgroundHandle(id=f"local-bg-{self._bg_seq}", ref=entry)
        self._bg[handle.id] = entry
        return handle

    async def background_status(self, handle: BackgroundHandle) -> dict:
        proc = handle.ref["proc"]
        return {"running": proc.returncode is None, "exit_code": proc.returncode}

    async def background_output_tail(self, handle: BackgroundHandle, limit: int = 4000) -> str:
        return b"".join(handle.ref["chunks"]).decode("utf-8", errors="replace")[-limit:]

    async def interrupt_background(self, handle: BackgroundHandle) -> None:
        proc = handle.ref["proc"]
        if proc.returncode is None:
            proc.kill()

    async def endpoint(self, port: int) -> EndpointInfo:
        return EndpointInfo(url=f"ws://127.0.0.1:{port}")


class OpenSandboxBackend:
    """OpenSandbox execd 后端:SDK 类型只许出现在本适配层(spec §3)。"""

    def __init__(self, sandbox, workspace_root: str = "/workspace"):
        self._sandbox = sandbox
        self._ws_root = workspace_root

    async def read_bytes(self, path: str) -> bytes:
        data = await self._sandbox.files.read_bytes(path)
        return data.encode("utf-8") if isinstance(data, str) else bytes(data)

    async def write_bytes(self, path: str, data: bytes) -> None:
        await self._sandbox.files.write_file(path, data)

    async def write_files(self, files: dict[str, bytes]) -> None:
        from opensandbox.models.filesystem import WriteEntry

        parents = sorted({posixpath.dirname(p) for p in files})
        for group in batched(parents, 64):
            await self._sandbox.files.create_directories([WriteEntry(path=p) for p in group])
        for group in batched(files.items(), 64):
            await self._sandbox.files.write_files([WriteEntry(path=p, data=data) for p, data in group])

    async def existing(self, paths: list[str]) -> set[str]:
        # 缺文件是常态;不走会打印 404 ERROR 的 SDK。只解析定长标志,不解析路径文本。
        command = f'for p in {shlex.join(paths)}; do if test -e "$p"; then echo 1; else echo 0; fi; done'
        code, output = await self.run(command, 10)
        flags = output.split()
        if code != 0 or len(flags) != len(paths) or not set(flags) <= {"0", "1"}:
            raise OSError("sandbox file probe failed")
        return {path for path, flag in zip(paths, flags) if flag == "1"}

    async def delete_file(self, path: str) -> None:
        await self._sandbox.files.delete_files([path])

    async def delete_dir(self, path: str) -> None:
        try:
            await self._sandbox.files.delete_directories([path])
        except Exception:
            # execd 对不存在目录可能报错:删除语义保持幂等,交给上层 exists 判断
            if await self.exists(path):
                raise

    async def create_dir(self, path: str) -> None:
        from opensandbox.models.filesystem import WriteEntry
        await self._sandbox.files.create_directories([WriteEntry(path=path)])

    async def move(self, src: str, dst: str) -> None:
        from opensandbox.models.filesystem import MoveEntry
        await self._sandbox.files.move_files([MoveEntry(src=src, dest=dst)])

    async def list_files(self, path: str) -> list[str]:
        # 用 find 递归列文件:search 的 pattern 语义各版本不一,find 结果稳定可解析
        exit_code, output = await self.run(f"find {shlex.quote(path)} -type f -print 2>/dev/null", 30)
        if exit_code not in (0, None):
            return []
        return [line.strip() for line in output.splitlines() if line.strip()]

    async def exists(self, path: str) -> bool:
        # 用 test -e 替代 get_file_info:文件不存在时 execd 返回 404 会导致 SDK 打印误导性 ERROR 堆栈
        exit_code, _ = await self.run(f"test -e {shlex.quote(path)}", 10)
        return exit_code == 0

    async def run(self, command: str, timeout_seconds: float) -> tuple[int | None, str]:
        from datetime import timedelta
        from opensandbox.models.execd import RunCommandOpts
        execution = await self._sandbox.commands.run(
            command,
            opts=RunCommandOpts(working_directory=self._ws_root, timeout=timedelta(seconds=timeout_seconds)),
        )
        return self._execution_result(execution)

    async def start_background(self, command: str) -> BackgroundHandle:
        from opensandbox.models.execd import RunCommandOpts
        execution = await self._sandbox.commands.run(
            command,
            opts=RunCommandOpts(background=True, working_directory=self._ws_root),
        )
        if not execution.id:
            raise RuntimeError("opensandbox background run returned no execution id")
        return BackgroundHandle(id=execution.id, ref=execution.id)

    async def background_status(self, handle: BackgroundHandle) -> dict:
        status = await self._sandbox.commands.get_command_status(handle.ref)
        return {"running": bool(status.running), "exit_code": status.exit_code}

    async def background_output_tail(self, handle: BackgroundHandle, limit: int = 4000) -> str:
        logs = await self._sandbox.commands.get_background_command_logs(handle.ref)
        return (logs.content or "")[-limit:]

    async def interrupt_background(self, handle: BackgroundHandle) -> None:
        await self._sandbox.commands.interrupt(handle.ref)

    async def endpoint(self, port: int) -> EndpointInfo:
        ep = await self._sandbox.get_endpoint(port)
        raw = ep.endpoint
        url = raw if raw.startswith(("ws://", "wss://")) else f"ws://{raw.lstrip('/')}"
        return EndpointInfo(url=url, headers=dict(ep.headers or {}))

    @staticmethod
    def _join_logs(messages) -> str:
        # execd 按行推送 OutputMessage 且不带尾部换行;未自带换行的分片之间补 \n
        parts: list[str] = []
        for m in messages:
            if parts and not parts[-1].endswith(("\n", "\r")) and not m.text.startswith(("\n", "\r")):
                parts.append("\n")
            parts.append(m.text)
        return "".join(parts)

    @staticmethod
    def _execution_result(execution) -> tuple[int | None, str]:
        stdout = OpenSandboxBackend._join_logs(execution.logs.stdout)
        stderr = OpenSandboxBackend._join_logs(execution.logs.stderr)
        output = f"{stdout}\n{stderr}" if stdout and stderr and not stdout.endswith("\n") else stdout + stderr
        exit_code = execution.exit_code
        if exit_code is None and execution.error is not None:
            exit_code = execution.error.exit_code
            if execution.error.value and execution.error.value not in output:
                err_line = f"{execution.error.name}: {execution.error.value}"
                output = f"{output}\n{err_line}" if output and not output.endswith("\n") else output + err_line
        return exit_code, output
