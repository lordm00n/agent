"""SandboxManager:session_id 是稳定身份,provider_sandbox_id 只是可变句柄。

同 session 复用存活沙箱;句柄失效则按同一宿主机子目录重挂重建(spec §2)。
严禁挂整个 SANDBOX_HOST_ROOT —— 只挂 sessions/<session_id> 子目录。
"""

import logging
import os
from dataclasses import dataclass
from datetime import timedelta

from .workspace import LocalWorkspaceBackend, OpenSandboxBackend, SandboxWorkspace

logger = logging.getLogger(__name__)


@dataclass
class SandboxHandle:
    session_id: str
    provider_sandbox_id: str | None
    host_path: str
    workspace: SandboxWorkspace
    sandbox: object = None  # OpenSandbox Sandbox 实例(本地后端时为 None)


class SandboxUnavailable(RuntimeError):
    """沙箱创建/重连失败:run 必须就此失败,禁止回退本地执行(spec §2)。"""


class SandboxManager:
    """生产实现走 OpenSandbox SDK;sandbox_factory 可注入以便测试。"""

    def __init__(self, settings, sandbox_factory=None):
        self._settings = settings
        self._factory = sandbox_factory  # async callable(session_id, host_path, provider_id, metadata) -> handle
        self._handles: dict[str, SandboxHandle] = {}

    def host_path_for(self, session_id: str) -> str:
        """session 的长期工作区目录:宿主机保留,只挂这个子目录。"""
        # session_id 来自服务端 uuid;仍做基本防逃逸校验
        if "/" in session_id or "\\" in session_id or session_id in (".", ".."):
            raise SandboxUnavailable(f"invalid session_id for sandbox: {session_id!r}")
        root = getattr(self._settings, "sandbox_host_root", "/tmp/opensandbox")
        return os.path.join(root, "sessions", session_id)

    @staticmethod
    async def _is_sandbox_healthy(sandbox) -> bool:
        try:
            return bool(await sandbox.is_healthy())
        except Exception:
            return False

    @staticmethod
    async def _close_sandbox(sandbox) -> None:
        close = getattr(sandbox, "close", None)
        if callable(close):
            try:
                await close()
            except Exception:
                logger.debug("failed to close unhealthy sandbox client", exc_info=True)

    async def ensure(self, session_id: str, user_id: str = "", agent_id: str = "", provider_sandbox_id: str | None = None) -> SandboxHandle:
        cached = self._handles.get(session_id)
        if cached is not None:
            if cached.sandbox is None or await self._is_sandbox_healthy(cached.sandbox):
                return cached
            logger.warning("cached sandbox %s for session %s unhealthy, recreating", cached.provider_sandbox_id, session_id)
            self._handles.pop(session_id, None)
            await self._close_sandbox(cached.sandbox)
            # 已知刚失效的是同一个 id 时置空,避免下面重复 connect 一次
            if provider_sandbox_id == cached.provider_sandbox_id:
                provider_sandbox_id = None
        host_path = self.host_path_for(session_id)
        if self._factory is None:
            os.makedirs(host_path, exist_ok=True)  # 真实挂载前宿主机目录必须先存在;注入 factory 自行建目录
        metadata = {
            "agent.session_id": session_id,
            "agent.user_id": user_id,
            "agent.agent_id": agent_id,
        }
        if self._factory is not None:
            handle = await self._factory(session_id, host_path, provider_sandbox_id, metadata)
        else:
            handle = await self._ensure_opensandbox(session_id, host_path, provider_sandbox_id, metadata)
        self._handles[session_id] = handle
        return handle

    async def _ensure_opensandbox(self, session_id, host_path, provider_sandbox_id, metadata) -> SandboxHandle:
        try:
            from opensandbox import Sandbox
            from opensandbox.config import ConnectionConfig
            from opensandbox.models.sandboxes import Host, Volume
        except ImportError as e:
            raise SandboxUnavailable("opensandbox SDK is not installed") from e
        config = ConnectionConfig(
            domain=self._settings.open_sandbox_domain,
            api_key=self._settings.open_sandbox_api_key or None,
        )
        sandbox = None
        if provider_sandbox_id:
            try:
                sandbox = await Sandbox.connect(provider_sandbox_id, connection_config=config)
                if not await sandbox.is_healthy():
                    sandbox = None
            except Exception as e:
                logger.warning("sandbox %s reconnect failed, recreating: %s", provider_sandbox_id, e)
                sandbox = None
        if sandbox is None:
            try:
                sandbox = await Sandbox.create(
                    self._settings.sandbox_image,
                    connection_config=config,
                    timeout=timedelta(seconds=self._settings.sandbox_idle_timeout_seconds),
                    metadata=metadata,
                    volumes=[Volume(name="workspace", host=Host(path=host_path), mountPath=self._settings.sandbox_workspace_root)],
                )
            except Exception as e:
                raise SandboxUnavailable(f"failed to create sandbox for session {session_id}: {e}") from e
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
        handle = self._handles.pop(session_id, None)
        if handle is not None and kill and handle.sandbox is not None:
            try:
                await handle.sandbox.kill()
            except Exception:
                logger.warning("failed to kill sandbox for session %s", session_id, exc_info=True)


def local_sandbox_manager(settings, root: str) -> SandboxManager:
    """本地模拟 manager(测试用):每个 session 一个子目录作挂载点,行为与真实挂载一致。"""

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
