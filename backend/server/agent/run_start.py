"""Run 启动校验、工作区准备与注册失败补偿。正式建会话和 run 由 RunManager 持锁完成。"""

import asyncio
import logging
import os
import re
from contextlib import AsyncExitStack
from dataclasses import dataclass, field

from server.a2a.tool import render_orchestration_section
from server.agent.agents_md import MAX_CHARS as AGENTS_MD_MAX_CHARS
from server.agent.agents_md import sync_down as sync_agents_md_down
from server.agent.context import system_message
from server.agent.run_context import history_view
from server.agent.run_state import RunBadRequest, RunConflict, RunNotFound, RunSetupFailed
from server.db import agents as agent_store
from server.db import attachments as att_store
from server.db import sandboxes as sandbox_store
from server.db import sessions as store
from server.db import skills as skill_store
from server.db import tasks as task_store
from server.db.models import ChatSession, Compaction, SandboxBinding
from server.local.workspace import LocalWorkspace
from server.sandbox.manager import SandboxHandle, SandboxManager, SandboxUnavailable
from server.skills.loader import SkillCatalog, scan_local_catalog, scan_workspace_catalog
from server.skills.prompt import render_skills_section
from server.skills.sync import manifest_hash, sync_skills

logger = logging.getLogger(__name__)


def derive_title(prompt: str, *, has_attachments: bool = False) -> str:
    """标题:折叠空白后按 Unicode 码点截前 10 字(Python str 切片即码点,emoji 不劈半);纯图回退「图片消息」。"""
    title = re.sub(r"\s+", " ", prompt).strip()[:10]
    return title or ("图片消息" if has_attachments else "")


@dataclass
class RunSetup:
    """用户发起和任务唤醒共用的启动快照。session 为空仅表示本轮将创建新会话。"""

    session_id: str
    user_id: str
    agent_id: str
    mode: str
    workspace_dir: str | None
    session: ChatSession | None = None
    history: list = field(default_factory=list)
    history_seqs: list = field(default_factory=list)
    latest: Compaction | None = None
    binding_pairs: list = field(default_factory=list)
    binding: SandboxBinding | None = None
    agents_md_hash: str = ""
    trigger: str = "user"
    parent_session_id: str | None = None
    parent_agent_id: str | None = None
    call_depth: int = 0
    orchestration_targets: list[dict] = field(default_factory=list)
    workspace_lease: AsyncExitStack = field(default_factory=AsyncExitStack)

    async def load(self, s, agents_md_hash: str) -> None:
        if self.session is not None:
            self.history, self.history_seqs, self.latest = await history_view(s, self.session_id)
        if self.mode == "sandbox":
            bindings = await skill_store.list_agent_skills(s, self.agent_id)
            self.binding_pairs = [(skill, version) for _b, skill, version in bindings]
            self.binding = await sandbox_store.get_binding(s, self.session_id)
            targets = await agent_store.list_orchestration_targets(s, self.agent_id)
            self.orchestration_targets = []
            for t in targets:
                t_bindings = await skill_store.list_agent_skills(s, t.id)
                self.orchestration_targets.append({
                    "id": t.id,
                    "name": t.name,
                    "skills": [{"name": sk.name, "description": sk.description} for _b, sk, _v in t_bindings],
                })
        self.agents_md_hash = agents_md_hash

    async def cleanup_unregistered_run(self, session_factory, run_id: str) -> None:
        """commit 后未能注册执行句柄:删除未交付的新会话,已有会话只标记本轮失败。"""
        async def cleanup() -> None:
            try:
                async with session_factory() as s:
                    if self.session is None:
                        await store.delete_session(s, self.user_id, self.session_id)
                    else:
                        await store.finish_run(s, run_id, "failed", error="run registration aborted")
            except Exception:
                logger.exception("failed to clean up unregistered run %s", run_id)

        task = asyncio.create_task(cleanup())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            pass  # 调用方会重抛原异常,补偿任务继续运行


def _require_local_mode(enabled: bool) -> None:
    if not enabled:
        raise RunBadRequest("当前部署已禁用 Local 模式。请新建沙箱会话，或联系管理员启用本地目录。")


async def user_setup(
    s, *, user_id: str, agent_id: str, session_id: str | None, out_session_id: str,
    mode: str, workspace_dir: str | None, active_by_session: dict[str, str], local_enabled: bool,
    trigger: str = "user", parent_session_id: str | None = None, parent_agent_id: str | None = None,
    call_depth: int = 0, attachment_ids: list[str] | None = None,
) -> RunSetup:
    agent = await agent_store.get_agent(s, agent_id)
    if agent is None:
        raise RunNotFound("agent not found")
    if attachment_ids:
        try:
            await att_store.check_draft_attachments(s, user_id, attachment_ids)
        except att_store.AttachmentBindError as exc:
            raise RunBadRequest(str(exc)) from None
    session = None
    if session_id is not None:
        session = await store.get_owned_session(s, user_id, session_id)
        if session is None or session.id != session_id or session.agent_id != agent_id or session.trigger == "subagent":
            raise RunNotFound("session not found")
        if session_id in active_by_session or await store.has_running_run(s, session_id):
            raise RunConflict("Session already has a running run; wait for it to finish and retry.")
        mode, workspace_dir = session.mode, session.workspace_dir
    elif mode == "local":
        _require_local_mode(local_enabled)
        if not workspace_dir or not workspace_dir.strip():
            raise RunBadRequest("workspace_dir is required for local mode")
        raw_dir = workspace_dir.strip()
        if not os.path.isabs(raw_dir):
            raise RunBadRequest(f"workspace_dir must be an absolute path: {raw_dir}")
        configured = await agent_store.list_local_dirs(s, agent_id)
        real_dir = os.path.realpath(raw_dir)
        if real_dir in configured:
            workspace_dir = real_dir
        elif raw_dir in configured:
            workspace_dir = raw_dir
        else:
            raise RunBadRequest(f"workspace_dir is not configured on agent: {raw_dir}")
    else:
        workspace_dir = None
    setup = RunSetup(
        out_session_id, user_id, agent_id, mode, workspace_dir, session,
        trigger=trigger, parent_session_id=parent_session_id, parent_agent_id=parent_agent_id,
        call_depth=call_depth,
    )
    await setup.load(s, agent.agents_md_hash)
    return setup


async def wakeup_setup(s, session_id: str) -> RunSetup | None:
    session = await s.get(ChatSession, session_id)
    if session is None:
        return None
    agent = await agent_store.get_agent(s, session.agent_id)
    if agent is None or await store.has_running_run(s, session_id):
        return None
    undelivered = await task_store.list_wakeup_eligible_tasks(s, session_id)
    # cancelled / interrupted 不主动唤醒,至少有一条 completed/failed 才启动 wakeup run
    if not any(t.status in ("completed", "failed") for t in undelivered):
        return None
    setup = RunSetup(
        session_id, session.user_id, session.agent_id, session.mode, session.workspace_dir, session,
        trigger="task_wakeup",
    )
    await setup.load(s, agent.agents_md_hash)
    return setup


@dataclass
class PreparedWorkspace:
    workspace: object
    catalog: SkillCatalog
    agents_md_text: str
    sandbox_handle: SandboxHandle | None = None
    agents_md_base: str = ""
    agents_md_remote: str = ""
    orchestration_targets: list[dict] = field(default_factory=list)

    def system_prefix(self) -> list:
        sections = [
            x
            for x in (
                self.agents_md_text,
                render_skills_section(self.catalog),
                render_orchestration_section(self.orchestration_targets),
            )
            if x
        ]
        system = "\n\n".join(sections)
        logger.info("assembled system prompt (%d chars):\n%s", len(system), system or "<empty>")
        return [system_message(system)] if system else []


async def prepare_workspace(setup: RunSetup, *, session_factory, sandbox_manager, storage, local_enabled: bool) -> PreparedWorkspace:
    """准备 Local 或 Sandbox 工作区。使用启动校验时的绑定快照,不跨沙箱调用持有 DB 连接。"""
    if setup.mode == "local":
        _require_local_mode(local_enabled)  # 续聊和后台唤醒以 DB 中的模式为准
        directory = setup.workspace_dir
        if not directory or not os.path.isabs(directory) or not os.path.isdir(directory):
            raise RunSetupFailed(f"local workspace directory does not exist: {directory}")
        try:
            workspace = LocalWorkspace(directory)
            agents_md_text = (
                (await workspace.read_text("AGENTS.md"))[:AGENTS_MD_MAX_CHARS]
                if await workspace.exists("AGENTS.md")
                else ""
            )
            catalog = await scan_local_catalog(workspace)
            return PreparedWorkspace(workspace, catalog, agents_md_text)
        except Exception as e:
            raise RunSetupFailed(f"local workspace setup failed: {e}") from e

    sid, user_id, agent_id = setup.session_id, setup.user_id, setup.agent_id
    try:
        binding = setup.binding
        if binding and isinstance(sandbox_manager, SandboxManager) and not sandbox_manager.matches_mount(binding):
            # connect 无法改变旧实例的挂载;缓存和 DB 的旧 id 都不能再复用。
            logger.warning("sandbox mount changed for session %s, recreating", sid)
            await sandbox_manager.release(sid)
            binding = None
        handle = await sandbox_manager.ensure(sid, user_id, agent_id, binding.provider_sandbox_id if binding else None)
        await setup.workspace_lease.enter_async_context(handle.lease())
        workspace = handle.workspace
        async with session_factory() as s:
            await sandbox_store.upsert_binding(
                s, sid, user_id, agent_id, handle.provider_sandbox_id, handle.host_path, workspace.root,
            )
        if setup.binding_pairs and storage is None:
            raise RunSetupFailed("object storage is not configured for skill sync")
        if storage is not None:
            manifest = await sync_skills(workspace, storage, setup.binding_pairs)
            async with session_factory() as s:
                await sandbox_store.upsert_skill_state(s, sid, manifest, manifest_hash(manifest))
        catalog = await scan_workspace_catalog(workspace)
        if setup.agents_md_hash and storage is None:
            raise RunSetupFailed("object storage is not configured for AGENTS.md")
        text, base = await sync_agents_md_down(workspace, storage, session_factory, agent_id)
        async with session_factory() as s:
            refreshed = await agent_store.get_agent(s, agent_id)
        remote = refreshed.agents_md_hash if refreshed else setup.agents_md_hash
        return PreparedWorkspace(workspace, catalog, text, handle, base, remote, setup.orchestration_targets)
    except RunSetupFailed:
        raise
    except SandboxUnavailable as e:
        raise RunSetupFailed(str(e)) from e
    except Exception as e:
        logger.exception("sandbox setup failed for session %s", sid)
        raise RunSetupFailed("沙箱工作区准备失败，请重试；若仍失败，请联系管理员检查沙箱和存储配置。") from e
