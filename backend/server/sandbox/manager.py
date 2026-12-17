"""SandboxManager:session_id 是稳定身份,provider_sandbox_id 只是可变句柄。

同 session 复用存活沙箱;句柄失效则按同一宿主机子目录重挂重建(spec §2)。
严禁挂整个 SANDBOX_HOST_ROOT —— 只挂 sessions/<session_id> 子目录。
"""

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from time import monotonic
from weakref import WeakValueDictionary

from server.settings import Settings

from .workspace import LocalWorkspaceBackend, OpenSandboxBackend, SandboxWorkspace

logger = logging.getLogger(__name__)


async def _close_client(sandbox) -> None:
    if sandbox is not None:
        try:
            await asyncio.shield(sandbox.close())
        except Exception:
            logger.warning("failed to close sandbox client", exc_info=True)


@dataclass
class SandboxHandle:
    session_id: str
    provider_sandbox_id: str | None
    host_path: str
    workspace: SandboxWorkspace
    sandbox: object = None  # OpenSandbox Sandbox 实例(本地后端时为 None)
    idle_since: float = 0
    users: int = 0
    retired: bool = False

    @asynccontextmanager
    async def lease(self):
        """准备、run 和转后台的工具分别借用;淘汰后由最后一个使用者关闭客户端。"""
        if self.retired and not self.users:
            raise SandboxUnavailable("沙箱连接已释放，请重试。")
        self.users += 1
        try:
            yield self
        finally:
            self.users -= 1
            if not self.users:
                self.idle_since = monotonic()
                if self.retired:
                    await _close_client(self.sandbox)

    async def retire(self) -> None:
        if not self.retired:
            self.retired = True
            if not self.users:
                await _close_client(self.sandbox)


class SandboxUnavailable(RuntimeError):
    """沙箱创建/重连失败:run 必须就此失败,禁止回退本地执行(spec §2)。"""


class SandboxManager:
    """生产实现走 OpenSandbox SDK;sandbox_factory 可注入以便测试。"""

    def __init__(self, settings, sandbox_factory=None):
        self._settings = settings
        self._factory = sandbox_factory  # async callable(session_id, host_path, provider_id, metadata) -> handle
        self._handles: dict[str, SandboxHandle] = {}
        self._shared_root = os.stat(settings.sandbox_host_root) if settings and settings.multi_instance else None
        self._capacity = (settings or Settings).sandbox_handle_cache_size
        self._idle_seconds = (settings or Settings).sandbox_handle_idle_seconds
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self._closed = False

    def host_path_for(self, session_id: str) -> str:
        """session 的长期工作区目录:宿主机保留,只挂这个子目录。"""
        # session_id 来自服务端 uuid;仍做基本防逃逸校验
        if not session_id or "/" in session_id or "\\" in session_id or session_id in (".", ".."):
            raise SandboxUnavailable(f"invalid session_id for sandbox: {session_id!r}")
        root = getattr(self._settings, "sandbox_host_root", "/tmp/opensandbox")
        return os.path.join(root, "sessions", session_id)

    def matches_mount(self, binding) -> bool:
        if not self._settings or not self._settings.open_sandbox_domain:
            return True  # 单机模拟不重连远端
        return (
            Path(binding.host_path) == Path(self.host_path_for(binding.session_id))
            and Path(binding.workspace_path) == Path(self._settings.sandbox_workspace_root)
        )

    def _require_open(self) -> None:
        if self._closed:
            raise SandboxUnavailable("沙箱服务正在关闭，请稍后重试。")

    def _prepare_mount(self, host_path: str) -> None:
        path = Path(host_path)
        root = path.parent.parent
        try:
            if self._shared_root is None:
                root.mkdir(parents=True, exist_ok=True)
            elif not os.path.samestat(self._shared_root, root.stat()):
                raise OSError("shared mount changed")
            # 不递归补建共享根,也不允许 sessions 或叶目录链接到其他会话。
            for directory in (path.parent, path):
                directory.mkdir(exist_ok=True)
                if directory.is_symlink():
                    raise OSError("workspace mount cannot be a symlink")
        except OSError as e:
            logger.exception("cannot prepare sandbox mount %s", path)
            raise SandboxUnavailable("沙箱目录不可用，请联系管理员检查共享挂载和目录权限后重试。") from e

    @staticmethod
    async def _is_sandbox_healthy(sandbox) -> bool:
        try:
            return bool(await sandbox.is_healthy())
        except Exception:
            logger.warning("sandbox health check failed", exc_info=True)
            return False

    async def ensure(self, session_id: str, user_id: str = "", agent_id: str = "", provider_sandbox_id: str | None = None) -> SandboxHandle:
        """返回后立即进入 handle.lease() 再 await;同会话串行,不同会话不互等 SDK。"""
        async with self._locks.setdefault(session_id, asyncio.Lock()):
            self._require_open()
            cutoff = monotonic() - self._idle_seconds
            for sid, cached in list(self._handles.items()):
                if not cached.users and cached.idle_since <= cutoff and self._handles.get(sid) is cached:
                    await self._handles.pop(sid).retire()
            return await self._ensure(session_id, user_id, agent_id, provider_sandbox_id)

    async def _ensure(self, session_id, user_id, agent_id, provider_sandbox_id) -> SandboxHandle:
        host_path = self.host_path_for(session_id)
        if self._factory is None:
            await asyncio.to_thread(self._prepare_mount, host_path)
        # 探活期间摘出缓存,其他会话淘汰时不会关掉正在检查的客户端。
        handle = self._handles.pop(session_id, None)
        try:
            if handle is not None:
                changed = provider_sandbox_id is not None and provider_sandbox_id != handle.provider_sandbox_id
                if changed or (handle.sandbox is not None and not await self._is_sandbox_healthy(handle.sandbox)):
                    if not changed:
                        logger.warning("cached sandbox %s unhealthy, recreating", handle.provider_sandbox_id)
                        provider_sandbox_id = None
                    await handle.retire()
                    handle = None
            if handle is None:
                self._require_open()  # 准备挂载或关闭旧连接期间可能已停机
                metadata = {"agent.session_id": session_id, "agent.user_id": user_id, "agent.agent_id": agent_id}
                factory = self._factory or self._ensure_opensandbox
                handle = await factory(session_id, host_path, provider_sandbox_id, metadata)

            # dict 的插入顺序即 LRU。优先淘汰空闲项,全忙时只摘缓存,等待借用归还。
            while len(self._handles) >= self._capacity:
                victim = next((k for k, h in self._handles.items() if not h.users), None)
                if victim is None:
                    victim = next(iter(self._handles))
                await self._handles.pop(victim).retire()
            self._require_open()
            handle.idle_since = monotonic()
            self._handles[session_id] = handle
            return handle
        except BaseException:
            if handle is not None:
                await handle.retire()
            raise

    async def _ensure_opensandbox(self, session_id, host_path, provider_sandbox_id, metadata) -> SandboxHandle:
        try:
            from opensandbox import Sandbox
            from opensandbox.config import ConnectionConfig
            from opensandbox.models.sandboxes import Host, Volume
        except ImportError as e:
            raise SandboxUnavailable("请联系管理员安装 OpenSandbox SDK 并重启后端。") from e
        config = ConnectionConfig(
            domain=self._settings.open_sandbox_domain,
            api_key=self._settings.open_sandbox_api_key or None,
        )
        sandbox = None
        if provider_sandbox_id:
            try:
                sandbox = await Sandbox.connect(provider_sandbox_id, connection_config=config)
            except Exception as e:
                logger.warning("sandbox %s reconnect failed, recreating: %s", provider_sandbox_id, e)
            else:
                healthy = False
                try:
                    healthy = await self._is_sandbox_healthy(sandbox)
                finally:
                    if not healthy:
                        await _close_client(sandbox)
                        sandbox = None
        if sandbox is None:
            self._require_open()  # 重连失败时不要在停机后新建远端实例
            try:
                sandbox = await Sandbox.create(
                    self._settings.sandbox_image,
                    connection_config=config,
                    timeout=timedelta(seconds=self._settings.sandbox_idle_timeout_seconds),
                    metadata=metadata,
                    volumes=[Volume(name="workspace", host=Host(path=host_path), mountPath=self._settings.sandbox_workspace_root)],
                )
            except Exception as e:
                logger.exception("failed to create sandbox for session %s", session_id)
                raise SandboxUnavailable("沙箱暂时不可用，请重试；若仍失败，请联系管理员检查 OpenSandbox 和共享挂载。") from e
        workspace = SandboxWorkspace(
            OpenSandboxBackend(sandbox, self._settings.sandbox_workspace_root),
            root=self._settings.sandbox_workspace_root,
        )
        return SandboxHandle(
            session_id=session_id,
            provider_sandbox_id=getattr(sandbox, "id", None) or provider_sandbox_id,
            host_path=host_path,
            workspace=workspace,
            sandbox=sandbox,
        )

    async def release(self, session_id: str, kill: bool = False) -> None:
        async with self._locks.setdefault(session_id, asyncio.Lock()):
            handle = self._handles.get(session_id)
            if handle is None:
                return
            if kill and (handle.users or self._shared_root is not None):
                raise SandboxUnavailable("不能销毁共享或使用中的沙箱。")
            self._handles.pop(session_id)
            try:
                if kill and handle.sandbox is not None:
                    await handle.sandbox.kill()
            finally:
                await handle.retire()

    async def close(self) -> None:
        self._closed = True
        handles, self._handles = self._handles, {}
        await asyncio.gather(*(handle.retire() for handle in handles.values()))


def local_sandbox_manager(settings, root: str) -> SandboxManager:
    """本地模拟 manager(测试用):每个 session 一个子目录作挂载点,行为与真实挂载一致。"""
    if settings and (settings.multi_instance or not settings.local_mode_enabled):
        raise ValueError("当前配置禁止本地模拟，请配置 OPEN_SANDBOX_DOMAIN")

    async def _factory(session_id, host_path, provider_sandbox_id, metadata):
        session_root = os.path.join(root, session_id)
        os.makedirs(session_root, exist_ok=True)
        workspace = SandboxWorkspace(LocalWorkspaceBackend(session_root), root="/workspace")
        return SandboxHandle(
            session_id=session_id,
            provider_sandbox_id=provider_sandbox_id or f"local-{session_id}",
            host_path=session_root,
            workspace=workspace,
        )

    return SandboxManager(settings, sandbox_factory=_factory)
