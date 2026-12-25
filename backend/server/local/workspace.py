"""LocalWorkspace:本机项目目录工作区实现。

以选定项目目录为工作目录(cwd);相对路径基于 root 拼接,绝对路径与 .. 放行
(个人本机 Agent,遵循进程 OS 权限)。codemode 临时目录落在系统 temp 下,不污染项目仓库。
"""

import asyncio
import os
import shutil
import signal
import tempfile
from pathlib import Path

from server.sandbox.workspace import BackgroundHandle, EndpointInfo, WorkspaceMode, _kill_process_group


class LocalWorkspace:
    mode: WorkspaceMode = "local"

    def __init__(self, root: str):
        if not root or not os.path.isabs(root):
            raise ValueError(f"local workspace root must be an absolute path: {root!r}")
        self.root = os.path.realpath(root)
        self._bg_seq = 0

    def resolve(self, path: str) -> str:
        """相对路径拼到 root,绝对路径与 .. 规范化放行;空路径拒绝。"""
        if not path:
            raise ValueError("path must not be empty")
        candidate = path if os.path.isabs(path) else os.path.join(self.root, path)
        return os.path.normpath(candidate)

    def scratch_dir(self, name: str) -> str:
        return os.path.join(tempfile.gettempdir(), f"agent-codemode-{name}")

    async def read_bytes(self, path: str) -> bytes:
        target = Path(self.resolve(path))
        return await asyncio.to_thread(target.read_bytes)

    async def read_text(self, path: str) -> str:
        return (await self.read_bytes(path)).decode("utf-8", errors="replace")

    async def write_bytes(self, path: str, data: bytes) -> None:
        resolved = self.resolve(path)
        target = Path(os.path.realpath(resolved) if os.path.islink(resolved) else resolved)

        def _write():
            target.parent.mkdir(parents=True, exist_ok=True)
            mode = target.stat().st_mode if target.exists() else None
            fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", dir=str(target.parent))
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    os.fsync(fh.fileno())
                if mode is not None:
                    os.chmod(tmp_name, mode)
                os.replace(tmp_name, target)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise

        await asyncio.to_thread(_write)

    async def write_text(self, path: str, content: str) -> None:
        await self.write_bytes(path, content.encode("utf-8"))

    async def delete_file(self, path: str) -> None:
        target = Path(self.resolve(path))

        def _delete():
            if target.is_file():
                target.unlink()

        await asyncio.to_thread(_delete)

    async def delete_dir(self, path: str) -> None:
        resolved = self.resolve(path)
        if os.path.realpath(resolved) in (self.root, "/"):
            raise ValueError("refusing to delete workspace root or filesystem root")
        await asyncio.to_thread(shutil.rmtree, resolved, True)

    async def create_dir(self, path: str) -> None:
        target = Path(self.resolve(path))
        await asyncio.to_thread(target.mkdir, parents=True, exist_ok=True)

    async def move(self, src: str, dst: str) -> None:
        src_p = Path(self.resolve(src))
        dst_p = Path(self.resolve(dst))

        def _move():
            dst_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(src_p), str(dst_p))

        await asyncio.to_thread(_move)

    async def list_files(self, path: str = ".") -> list[str]:
        """递归列文件:落在 root 内返回相对 root 的正斜杠路径,root 外返回绝对路径。"""
        base = Path(self.resolve(path))
        root_path = Path(self.root)

        def _list() -> list[str]:
            if not base.exists():
                return []
            items = [base] if base.is_file() else [p for p in sorted(base.rglob("*")) if p.is_file()]
            out: list[str] = []
            for p in items:
                try:
                    out.append(str(p.relative_to(root_path)).replace("\\", "/"))
                except ValueError:
                    out.append(str(p))
            return sorted(out)

        return await asyncio.to_thread(_list)

    async def exists(self, path: str) -> bool:
        target = Path(self.resolve(path))
        return await asyncio.to_thread(target.exists)

    async def run(self, command: str, timeout_seconds: float = 30) -> tuple[int | None, str]:
        proc = await asyncio.create_subprocess_shell(
            command,
            cwd=self.root,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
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
            command,
            cwd=self.root,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        self._bg_seq += 1
        entry: dict = {"proc": proc, "chunks": []}

        async def _drain():
            while True:
                chunk = await proc.stdout.read(65536)
                if not chunk:
                    return
                entry["chunks"].append(chunk)
                if sum(len(c) for c in entry["chunks"]) > 65536:
                    entry["chunks"] = entry["chunks"][-8:]

        entry["task"] = asyncio.create_task(_drain())
        return BackgroundHandle(id=f"local-bg-{self._bg_seq}", ref=entry)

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
