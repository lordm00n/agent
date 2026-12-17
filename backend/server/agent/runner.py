"""RunManager:把 agent_loop 的执行从 HTTP 请求上摘下来(spec §4/§7)。

属主保留执行句柄,Redis 协调会话、重放事件和转发取消;终局以 DB CAS 为准。
订阅者断开只释放自己的读连接,不影响后台 task。
"""

import asyncio
import json
import logging
import os
import re
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager
from dataclasses import dataclass, field

from redis.exceptions import RedisError

from server.agent import compaction as comp
from server.agent.agents_md import MAX_CHARS as AGENTS_MD_MAX_CHARS
from server.agent.agents_md import sync_down as sync_agents_md_down
from server.agent.agents_md import sync_up as sync_agents_md_up
from server.agent.context import repair_run_messages, system_message, task_result_message, user_message
from server.agent.hooks import BeforeSessionStartContext, HookEvent, HookRegistry, RunDoneContext
from server.agent.events import (
    AgentEvent,
    CancelledEvent,
    CompactionEndEvent,
    CompactionStartEvent,
    DoneEvent,
    ErrorEvent,
    decode_event,
    encode_event,
)
from server.agent.loop import agent_loop
from server.agent.run_lease import session_lease
from server.db import agents as agent_store
from server.db import compactions as comp_store
from server.db import messages as msg_store
from server.db import sandboxes as sandbox_store
from server.db import sessions as store
from server.db import skills as skill_store
from server.db import tasks as task_store
from server.db.models import ChatSession, Run
from server.llm.openai_client import Finish, TextDelta
from server.local.workspace import LocalWorkspace
from server.sandbox.manager import SandboxManager, local_sandbox_manager
from server.skills.expand import expand_skill_commands
from server.skills.loader import scan_local_catalog, scan_workspace_catalog
from server.skills.prompt import render_skills_section
from server.skills.sync import manifest_hash, sync_skills
from server.tools.builtin import build_registry
from server.tools.dispatcher import ExecutionContext

logger = logging.getLogger(__name__)

_SESSION_LEASE_SECONDS = 30
_EVENT_TTL_SECONDS = 3600
_CANCEL_TIMEOUT = 5
_CANCEL_UNCONFIRMED = "尚未确认生成已停止，请刷新会话后重试。"
_STREAM_UNAVAILABLE = "暂时无法获取生成进度，请刷新会话重试。"


class RunNotFound(Exception):
    """agent/session/run 不存在或不属于该用户 —— 路由统一转 404。"""


class RunBadRequest(Exception):
    """请求参数违反业务约束(如 Local 模式缺 workspace_dir 或未配置在 Agent 上)—— 路由转 400。"""


class RunConflict(Exception):
    """同一 session 已有 running 的 run —— 路由转 409。"""


class RunSetupFailed(Exception):
    """工作区准备或跨实例协调失败,路由转 503。"""


class _RunRevoked(asyncio.CancelledError):
    """reaper 或删除已收回执行权;穿过 agent_loop 的异常围栏,不再尝试翻库。"""


def derive_title(prompt: str) -> str:
    """标题:折叠空白后按 Unicode 码点截前 10 字(Python str 切片即码点,emoji 不劈半)。"""
    return re.sub(r"\s+", " ", prompt).strip()[:10]


@dataclass
class RunState:
    run_id: str
    session_id: str
    user_id: str
    agent_id: str = ""
    prompt: str = ""
    messages: list = field(default_factory=list)  # 与 _execute 的 messages 同一列表引用(run_done 快照用)
    event_seq: int = 0
    buffer: list = field(default_factory=list)  # [(seq, event)],seq 从 1 递增
    condition: asyncio.Condition = field(default_factory=asyncio.Condition)
    task: asyncio.Task | None = None
    finish_task: asyncio.Task | None = None  # 独立终局收尾任务,避免重复 cancel 打断落库与广播
    cancel_task: asyncio.Task | None = None
    writing: bool = False
    shutdown_requested: bool = False  # 优雅停机取消时置 True,终局记 interrupted 而非 cancelled
    finished: bool = False
    final_status: str | None = None
    seqs: list = field(default_factory=list)  # 与 loop 的 messages 平行:真实消息的 DB seq,system/摘要/占位为 None
    boundary_seq: int = 0
    summary: str | None = None
    compaction_created_at: object = None
    registry: object = None  # 本 run 的 registry(绑该 session 沙箱 + catalog 快照)
    agents_md_workspace: object = None  # 本 run 沙箱(AGENTS.md 回写用;None = 不回写)
    agents_md_agent_id: str = ""
    agents_md_base_hash: str = ""  # run 开始同步后的本地基线 hash
    agents_md_remote_hash: str = ""  # run 开始时的 DB 指针(CAS 期望值)
    suppress_idle_wakeup: bool = False  # 删 session 取消时置 True,防终局回调误触唤醒


class RunManager:
    """每实例一份;只有直接构造且未注入 Redis 时使用单机缓冲和锁。"""

    def __init__(self, session_factory, llm, registry=None, workspace_root: str = "/tmp", model: str = "gpt-4o-mini", compaction_profile=None, sandbox_manager=None, storage=None, settings=None, hooks=None, task_manager=None, *, instance_id: str = "", redis_client=None):
        self._factory = session_factory
        self._llm = llm
        self._instance_id = instance_id
        self._redis = redis_client
        self._cancel_listener: asyncio.Task | None = None
        self._starting: set[asyncio.Future] = set()
        self._shutting_down = False
        self._hooks = hooks if hooks is not None else HookRegistry()
        self._task_manager = task_manager
        if task_manager is not None:
            task_manager.bind_wakeup(self.start_wakeup_run)
        # registry 非空 = 调用方注入的固定 registry(测试);生产为 None,每 run 现建
        self._registry = registry
        self._workspace_root = workspace_root
        self._model = model
        self._compaction_profile = compaction_profile
        self._storage = storage
        if sandbox_manager is not None:
            self._sandbox_manager = sandbox_manager
        elif settings is not None and getattr(settings, "open_sandbox_domain", ""):
            self._sandbox_manager = SandboxManager(settings)
        else:
            # 未配置 OpenSandbox:workspace 下模拟挂载(目录语义与真实挂载一致)
            import os as _os
            self._sandbox_manager = local_sandbox_manager(settings, _os.path.join(workspace_root, ".sandbox-sessions"))
        self._runs: dict[str, RunState] = {}
        self._active_by_session: dict[str, str] = {}
        self._start_locks: dict[str, asyncio.Lock] = {}
        self._start_lock_refs: dict[str, int] = {}

    # 取锁/还引用均无 await,事件循环内天然原子;等待者先计数,保证有人持有或等待时锁不被删表
    def _retain_start_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._start_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._start_locks[session_id] = lock
            self._start_lock_refs[session_id] = 0
        self._start_lock_refs[session_id] += 1
        return lock

    def _release_start_lock(self, session_id: str, lock: asyncio.Lock) -> None:
        refs = self._start_lock_refs[session_id] - 1
        if refs > 0:
            self._start_lock_refs[session_id] = refs
            return
        del self._start_lock_refs[session_id]
        if self._start_locks.get(session_id) is lock:
            del self._start_locks[session_id]

    @asynccontextmanager
    async def _session_lock(self, session_id: str):
        if self._redis is not None:
            try:
                async with session_lease(self._redis, session_id, _SESSION_LEASE_SECONDS) as lock:
                    yield lock
            except (RedisError, OSError) as exc:
                logger.warning("session coordination failed for %s", session_id, exc_info=True)
                raise RunSetupFailed("暂时无法锁定会话，请稍后重试。") from exc
            return
        lock = self._retain_start_lock(session_id)
        try:
            async with lock:
                yield None
        finally:
            self._release_start_lock(session_id, lock)

    async def _check_lease(self, lease) -> None:
        if self._shutting_down:
            raise RunSetupFailed("server is shutting down")
        # 长准备结束、写库前再次核对 token,防事件循环暂停期间租约被接替。
        if lease is not None:
            await lease.reacquire()

    @asynccontextmanager
    async def _start_guard(self, session_id: str):
        if self._shutting_down:
            raise RunSetupFailed("server is shutting down")
        done = asyncio.get_running_loop().create_future()
        self._starting.add(done)
        try:
            async with self._session_lock(session_id) as lease:
                yield lease
        finally:
            done.set_result(None)
            self._starting.remove(done)

    async def _lock_session_row(self, s, session_id: str, user_id: str, lease) -> None:
        # Redis 租约覆盖长准备;真正写入前锁住同一会话行到 commit,防验租后暂停被另一实例接替。
        sess = await s.get(ChatSession, session_id, with_for_update=True)
        if sess is None or sess.id != session_id or sess.user_id != user_id:
            raise RunNotFound("session not found")
        await self._check_lease(lease)

    async def start_run(
        self,
        user_id: str,
        agent_id: str,
        session_id: str | None,
        content: str,
        mode: str = "sandbox",
        workspace_dir: str | None = None,
    ):
        """校验归属/串行 → 准备工作区(Sandbox 或 Local) → 扫描/展开 → 建 run → 后台 task。

        准备失败抛 RunSetupFailed(503);参数约束失败抛 RunBadRequest(400)。
        返回 (session_id, run_id)。
        """
        # 锁 key 进锁前定:已有 session 用传入 id,新 session 预生成 id(随机 id 天然无争用)
        out_session_id = session_id if session_id is not None else ChatSession.new_id()
        started = None
        try:
            async with self._start_guard(out_session_id) as lease:
                started = await self._start_run_locked(
                    user_id=user_id, agent_id=agent_id, session_id=session_id,
                    out_session_id=out_session_id, content=content,
                    mode=mode, workspace_dir=workspace_dir, lease=lease,
                )
            return started
        except asyncio.CancelledError:
            if started is not None:  # 注册后等待 Redis 解锁时断连,路由还拿不到 ID
                await self.discard_start(user_id, *started, draft=session_id is None)
            raise

    async def discard_start(self, user_id: str, session_id: str, run_id: str, *, draft: bool) -> None:
        """响应头交付前客户端断连:新建会话清草稿,已有会话只停本轮。"""
        state = self._runs.get(run_id)
        if state and state.user_id == user_id:
            # 此处一定是本机刚注册的 run,不能让 Redis 瞬断或客户端取消确认超时阻止真正的停机。
            await asyncio.shield(self._request_cancel(state, draft))
        if not draft:
            return
        for attempt in range(3):
            try:
                await self.delete_session(user_id, session_id, draft_run_id=run_id)
                return
            except (RunNotFound, RunConflict):
                return  # 已删或有新一轮,不再属于本次草稿
            except RunSetupFailed:
                logger.warning("draft cleanup failed for %s (attempt %d)", run_id, attempt + 1, exc_info=True)
                if attempt < 2:
                    await asyncio.sleep(0.1 * 2**attempt)

    async def _start_run_locked(
        self,
        user_id: str,
        agent_id: str,
        session_id: str | None,
        out_session_id: str,
        content: str,
        lease,
        mode: str = "sandbox",
        workspace_dir: str | None = None,
    ):
        if self._shutting_down:
            raise RunSetupFailed("server is shutting down")
        # 1) 先验归属、模式与串行(新 session 已预生成 id,沙箱 ensure 要用它作稳定身份)
        async with self._factory() as s:
            agent = await agent_store.get_agent(s, agent_id)
            if agent is None:
                raise RunNotFound("agent not found")
            agents_md_hash = agent.agents_md_hash
            history, history_seqs, latest = [], [], None
            sess_obj = None
            if session_id is not None:
                sess_obj = await store.get_owned_session(s, user_id, session_id)
                if sess_obj is None or sess_obj.id != session_id or sess_obj.agent_id != agent_id:
                    raise RunNotFound("session not found")
                if session_id in self._active_by_session or await store.has_running_run(s, session_id):
                    raise RunConflict("session already has a running run")
                history, history_seqs, latest = await self._history_view(s, session_id)
                effective_mode = sess_obj.mode
                effective_dir = sess_obj.workspace_dir
            else:
                effective_mode = mode
                if effective_mode == "local":
                    if not workspace_dir or not workspace_dir.strip():
                        raise RunBadRequest("workspace_dir is required for local mode")
                    raw_dir = workspace_dir.strip()
                    if not os.path.isabs(raw_dir):
                        raise RunBadRequest(f"workspace_dir must be an absolute path: {raw_dir}")
                    configured = await agent_store.list_local_dirs(s, agent_id)
                    real_dir = os.path.realpath(raw_dir)
                    if real_dir in configured:
                        effective_dir = real_dir
                    elif raw_dir in configured:
                        effective_dir = raw_dir
                    else:
                        raise RunBadRequest(f"workspace_dir is not configured on agent: {raw_dir}")
                else:
                    effective_dir = None
            if effective_mode == "sandbox":
                bindings = await skill_store.list_agent_skills(s, agent_id)
                binding_pairs = [(skill, version) for _b, skill, version in bindings]
                existing_binding = await sandbox_store.get_binding(s, out_session_id)
                provider_id = existing_binding.provider_sandbox_id if existing_binding else None
            else:
                binding_pairs, provider_id = [], None

        # 2) 按 session mode 分流准备工作区:任一步失败在建正式记录前收敛
        workspace, catalog, agents_md_text, agents_md_workspace, agents_md_base, agents_md_remote = (
            await self._prepare_workspace(
                effective_mode, effective_dir, out_session_id, user_id, agent_id,
                binding_pairs, provider_id, agents_md_hash,
            )
        )

        # 3) 展开与 system 拼装都消费本 run 的 catalog 快照;messages 先拼好,新 session 落库前过 hook
        expanded = expand_skill_commands(content, catalog)
        sections = [x for x in (agents_md_text, render_skills_section(catalog)) if x]
        system = "\n\n".join(sections)
        prefix = [system_message(system)] if system else []
        first_user = user_message(expanded)
        run_id = Run.new_id()
        if sess_obj is None:
            messages = prefix + [first_user]
            # hook 只改内存;与 session 同事务落库,session 行本身即"只注入一次"标记
            await self._hooks.emit(HookEvent.BEFORE_SESSION_START, BeforeSessionStartContext(
                user_id=user_id, agent_id=agent_id, session_id=out_session_id, prompt=content, messages=messages,
            ))
        # registry 在落库前组装:组装失败不污染 DB,且 commit 后无需再做重操作即可零 await 注册
        registry = self._registry or build_registry(
            workspace, catalog,
            ExecutionContext(
                user_id=user_id, agent_id=agent_id, session_id=out_session_id,
                run_id=run_id, workspace=workspace, task_manager=self._task_manager,
            ),
        )
        await self._check_lease(lease)
        registered = False
        try:
            initial_seqs: list[int] = []
            async with self._factory() as s:
                if sess_obj is not None:
                    await self._lock_session_row(s, out_session_id, user_id, lease)
                    if await store.has_running_run(s, out_session_id):
                        raise RunConflict("session already has a running run")
                    undelivered = await task_store.list_undelivered_terminal_tasks(s, out_session_id)
                    initial_msgs = [task_result_message(undelivered), first_user] if undelivered else [first_user]
                    run = await store.create_run(
                        s, sess_obj, prompt=content, initial_messages=initial_msgs,
                        trigger="user", deliver_task_ids=[t.id for t in undelivered] or None,
                        run_id=run_id, owner_instance_id=self._instance_id, seqs_out=initial_seqs,
                    )
                    messages = prefix + history + initial_msgs
                    seqs = [None] * len(prefix) + history_seqs + initial_seqs
                else:
                    sess_obj, run = await store.create_session_and_run(
                        s, user_id=user_id, agent_id=agent_id, session_id=out_session_id,
                        title=derive_title(content), prompt=content, initial_messages=messages[len(prefix):],
                        mode=effective_mode, workspace_dir=effective_dir,
                        run_id=run_id, owner_instance_id=self._instance_id, seqs_out=initial_seqs,
                    )
                    seqs = [None] * len(prefix) + initial_seqs
            # 退出 DB session 后零 await 点内注册并拉起 task;若 commit/close 期间被取消则尚未拉起 task,走 except 清理
            self._register_and_launch(
                run_id=run.id, session_id=out_session_id, user_id=user_id, agent_id=agent_id,
                prompt=content, messages=messages, seqs=seqs, registry=registry, latest=latest,
                agents_md_workspace=agents_md_workspace,
                agents_md_base=agents_md_base, agents_md_remote=agents_md_remote,
            )
            registered = True
        except BaseException:
            if not registered:
                await self._cleanup_unregistered_run(
                    run_id,
                    delete_session=(user_id, out_session_id) if session_id is None else None,
                )
            raise
        return out_session_id, run.id

    async def start_wakeup_run(self, session_id: str) -> str | None:
        """后台任务完成/失败后按 session_id 串行唤醒 Agent;忙或无未投递完成/失败任务直接空返。"""
        if self._shutting_down:
            return None
        async with self._start_guard(session_id) as lease:
            return await self._start_wakeup_run_locked(session_id, lease)

    async def _start_wakeup_run_locked(self, session_id: str, lease) -> str | None:
        if self._shutting_down or session_id in self._active_by_session:
            return None
        async with self._factory() as s:
            sess_obj = await s.get(ChatSession, session_id)
            if sess_obj is None:
                return None
            agent = await agent_store.get_agent(s, sess_obj.agent_id)
            if agent is None:
                return None
            if await store.has_running_run(s, session_id):
                return None
            undelivered = await task_store.list_undelivered_terminal_tasks(s, session_id)
            # cancelled / interrupted 不主动唤醒,至少有一条 completed/failed 才启动 wakeup run
            if not any(t.status in ("completed", "failed") for t in undelivered):
                return None
            history, history_seqs, latest = await self._history_view(s, session_id)
            agents_md_hash = agent.agents_md_hash
            if sess_obj.mode == "sandbox":
                bindings = await skill_store.list_agent_skills(s, sess_obj.agent_id)
                binding_pairs = [(skill, version) for _b, skill, version in bindings]
                existing_binding = await sandbox_store.get_binding(s, session_id)
                provider_id = existing_binding.provider_sandbox_id if existing_binding else None
            else:
                binding_pairs, provider_id = [], None

        workspace, catalog, agents_md_text, agents_md_workspace, agents_md_base, agents_md_remote = (
            await self._prepare_workspace(
                sess_obj.mode, sess_obj.workspace_dir, session_id, sess_obj.user_id, sess_obj.agent_id,
                binding_pairs, provider_id, agents_md_hash,
            )
        )
        sections = [x for x in (agents_md_text, render_skills_section(catalog)) if x]
        system = "\n\n".join(sections)
        prefix = [system_message(system)] if system else []

        # 同事务再次捞未投递(合并 workspace 准备期间刚完成的任务)→ 建 task_wakeup run → 标已投递
        await self._check_lease(lease)
        run_id = Run.new_id()
        registered = False
        try:
            initial_seqs: list[int] = []
            async with self._factory() as s:
                await self._lock_session_row(s, session_id, sess_obj.user_id, lease)
                if session_id in self._active_by_session or await store.has_running_run(s, session_id):
                    return None
                undelivered = await task_store.list_undelivered_terminal_tasks(s, session_id)
                if not any(t.status in ("completed", "failed") for t in undelivered):
                    return None
                tr_msg = task_result_message(undelivered)
                registry = self._registry or build_registry(
                    workspace, catalog,
                    ExecutionContext(
                        user_id=sess_obj.user_id, agent_id=sess_obj.agent_id, session_id=session_id,
                        run_id=run_id, workspace=workspace, task_manager=self._task_manager,
                    ),
                )
                run = await store.create_run(
                    s, sess_obj, prompt="", initial_messages=[tr_msg],
                    trigger="task_wakeup", deliver_task_ids=[t.id for t in undelivered],
                    run_id=run_id, owner_instance_id=self._instance_id, seqs_out=initial_seqs,
                )
                messages = prefix + history + [tr_msg]
                seqs = [None] * len(prefix) + history_seqs + initial_seqs
            self._register_and_launch(
                run_id=run.id, session_id=session_id, user_id=sess_obj.user_id, agent_id=sess_obj.agent_id,
                prompt="", messages=messages, seqs=seqs, registry=registry, latest=latest,
                agents_md_workspace=agents_md_workspace,
                agents_md_base=agents_md_base, agents_md_remote=agents_md_remote,
            )
            registered = True
        except BaseException:
            if not registered:
                await self._cleanup_unregistered_run(run_id)
            raise
        return run.id

    def _register_and_launch(
        self,
        *,
        run_id: str,
        session_id: str,
        user_id: str,
        agent_id: str,
        prompt: str,
        messages: list,
        seqs: list,
        registry,
        latest,
        agents_md_workspace,
        agents_md_base: str,
        agents_md_remote: str,
    ) -> RunState:
        """同步注册 RunState 并拉起后台 _execute task(无 await,紧贴 commit 调用)。"""
        if self._shutting_down:
            raise RunSetupFailed("server is shutting down")
        state = RunState(
            run_id=run_id, session_id=session_id, user_id=user_id, registry=registry,
            agent_id=agent_id, prompt=prompt, messages=messages,
            agents_md_workspace=agents_md_workspace, agents_md_agent_id=agent_id,
            agents_md_base_hash=agents_md_base, agents_md_remote_hash=agents_md_remote,
        )
        if latest is not None:
            state.boundary_seq = latest.boundary_seq
            state.summary = latest.summary
            state.compaction_created_at = latest.created_at
        self._runs[run_id] = state
        self._active_by_session[session_id] = run_id
        state.task = asyncio.create_task(self._execute(state, messages, seqs))
        return state

    async def _cleanup_unregistered_run(
        self,
        run_id: str,
        *,
        delete_session: tuple[str, str] | None = None,
    ) -> None:
        """commit 后若因取消/异常未能注册进 _runs,尽力清理 DB(新建未交付会话直接删,已有会话翻 failed)。"""
        async def _cleanup() -> None:
            try:
                async with self._factory() as s:
                    if delete_session is not None:
                        uid, sid = delete_session
                        await store.delete_session(s, uid, sid)
                    else:
                        await store.finish_run(s, run_id, "failed", error="run registration aborted")
            except Exception:
                logger.exception("failed to clean up unregistered run %s", run_id)

        task = asyncio.create_task(_cleanup())
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            pass

    async def _prepare_workspace(
        self,
        effective_mode: str,
        effective_dir: str | None,
        out_session_id: str,
        user_id: str,
        agent_id: str,
        binding_pairs: list,
        provider_id: str | None,
        agents_md_hash: str,
    ):
        agents_md_workspace = None
        agents_md_base = ""
        agents_md_remote = ""
        if effective_mode == "local":
            if not effective_dir or not os.path.isabs(effective_dir) or not os.path.isdir(effective_dir):
                raise RunSetupFailed(f"local workspace directory does not exist: {effective_dir}")
            try:
                workspace = LocalWorkspace(effective_dir)
                agents_md_text = (
                    (await workspace.read_text("AGENTS.md"))[:AGENTS_MD_MAX_CHARS]
                    if await workspace.exists("AGENTS.md")
                    else ""
                )
                catalog = await scan_local_catalog(workspace)
            except Exception as e:
                raise RunSetupFailed(f"local workspace setup failed: {e}") from e
        else:
            try:
                handle = await self._sandbox_manager.ensure(out_session_id, user_id, agent_id, provider_id)
                workspace = handle.workspace
                async with self._factory() as s:
                    await sandbox_store.upsert_binding(s, out_session_id, user_id, agent_id, handle.provider_sandbox_id, handle.host_path)
                if binding_pairs and self._storage is None:
                    raise RunSetupFailed("object storage is not configured for skill sync")
                if self._storage is not None:
                    manifest = await sync_skills(workspace, self._storage, binding_pairs)
                    async with self._factory() as s:
                        await sandbox_store.upsert_skill_state(s, out_session_id, manifest, manifest_hash(manifest))
                catalog = await scan_workspace_catalog(workspace)
                if agents_md_hash and self._storage is None:
                    raise RunSetupFailed("object storage is not configured for AGENTS.md")
                agents_md_text, agents_md_base = await sync_agents_md_down(
                    workspace, self._storage, self._factory, agent_id
                )
                async with self._factory() as s:
                    refreshed = await agent_store.get_agent(s, agent_id)
                agents_md_remote = refreshed.agents_md_hash if refreshed else agents_md_hash
                agents_md_workspace = workspace
            except RunSetupFailed:
                raise
            except Exception as e:
                raise RunSetupFailed(f"sandbox setup failed: {e}") from e
        return workspace, catalog, agents_md_text, agents_md_workspace, agents_md_base, agents_md_remote

    async def _history_view(self, s, session_id: str):
        """拼历史视图:最新检查点之后的已落库消息按 run 分组修补。

        返回 (messages, seqs, latest_compaction);摘要以一条 user 消息置于最前,
        修补占位与摘要的 seq 为 None,真实消息带各自 DB seq 供压缩对齐。
        """
        rows = await msg_store.list_session_messages(s, session_id)
        runs = await store.list_runs(s, session_id)
        latest = await comp_store.latest_compaction(s, session_id)
        boundary = 0
        if latest is not None:
            if latest.boundary_seq > (rows[-1].seq if rows else 0):
                logger.warning("ignore compaction %s: boundary beyond history in session %s", latest.id, session_id)
                latest = None
            else:
                boundary = latest.boundary_seq
        history: list = []
        seqs: list = []
        for run in runs:
            run_rows = [r for r in rows if r.run_id == run.id and r.seq > boundary]
            if not run_rows:
                continue
            dicts = [msg_store.message_to_dict(r) for r in run_rows]
            repaired = repair_run_messages(dicts, run.status)
            if repaired is None:
                logger.warning("skip damaged run %s in session %s context", run.id, session_id)
                continue
            seq_by_obj = {id(d): r.seq for d, r in zip(dicts, run_rows)}
            history.extend(repaired)
            seqs.extend(seq_by_obj.get(id(m)) for m in repaired)
        if latest is not None:
            history = [comp.summary_message(latest.summary)] + history
            seqs = [None] + seqs
        return history, seqs, latest

    async def _require_owner(self, s, state: RunState) -> None:
        if self._redis is None:
            return
        # 共享行锁持有到消息提交或 XADD 完成;reaper 的 UPDATE 与本次写入只能有一个先发生。
        run = await s.get(Run, state.run_id, with_for_update={"read": True})
        if run is None or run.status != "running" or run.owner_instance_id != self._instance_id:
            if run is not None and run.status != "running":
                state.final_status = run.status
            raise _RunRevoked()

    @asynccontextmanager
    async def _run_write(self, state: RunState):
        # 中断数据库游标可能使终局 CAS 等待自身未释放的读锁。仅将取消推迟到当前写事务结束。
        state.writing = True
        try:
            async with self._factory() as s:
                if not state.finished:
                    await self._require_owner(s, state)
                yield s
        finally:
            state.writing = False
        if not state.finished and (state.cancel_task is not None or state.shutdown_requested):
            raise asyncio.CancelledError

    async def _persist_message(self, state: RunState, message: dict, usage_tokens=None) -> None:
        """loop 的 on_message 回调:逐条独立事务落库并回填 seq;失败包装成 persistence 错误上抛。"""
        try:
            async with self._run_write(state) as s:
                row = await msg_store.append_message(
                    s, state.session_id, state.run_id, message, usage_tokens=usage_tokens
                )
            state.seqs.append(row.seq)
        except Exception as e:
            logger.exception("message persistence failed for run %s", state.run_id)
            raise RuntimeError(f"message persistence failed: {e}") from e

    async def _before_request(self, state: RunState, messages: list) -> None:
        """loop 的 before_request 回调:超阈值时摘要旧段、写检查点、就地改写上下文。"""
        profile = self._compaction_profile
        if profile is None:
            return
        prefix_len = 1 if messages and messages[0].get("role") == "system" else 0
        retained_start = prefix_len + (1 if state.summary is not None else 0)
        async with self._factory() as s:
            rows = await msg_store.list_session_messages(s, state.session_id)
        usage_by_seq = {r.seq: (r.usage_tokens, r.created_at) for r in rows if r.usage_tokens}
        registry = state.registry or self._registry
        tools_tokens = comp.estimate_text(json.dumps(registry.schemas(), ensure_ascii=False)) if registry is not None else 0
        tokens = comp.estimate_context_tokens(
            messages, state.seqs, usage_by_seq,
            compaction_created_at=state.compaction_created_at, extra_tokens=tools_tokens,
        )
        if tokens <= profile.context_window - profile.reserve_tokens:
            return
        candidate = comp.choose_boundary(
            messages[retained_start:], state.seqs[retained_start:],
            profile.keep_recent_tokens, state.boundary_seq,
        )
        if candidate is None:
            return
        await self._publish(state, CompactionStartEvent())
        try:
            segment = [
                msg_store.message_to_dict(r) for r in rows if state.boundary_seq < r.seq <= candidate
            ]
            summary = await self._generate_summary(state.summary, segment)
            async with self._run_write(state) as s:
                row = await comp_store.append_compaction(
                    s, state.session_id, boundary_seq=candidate, summary=summary,
                    tokens_before=tokens, model=self._model,
                )
        except Exception as e:
            logger.exception("compaction failed for run %s", state.run_id)
            raise RuntimeError(f"compaction failed: {e}") from e
        retained_messages = messages[retained_start:]
        retained_seqs = state.seqs[retained_start:]
        cut = next(i for i, seq in enumerate(retained_seqs) if seq is not None and seq > candidate)
        messages[:] = messages[:prefix_len] + [comp.summary_message(summary)] + retained_messages[cut:]
        state.seqs[:] = state.seqs[:prefix_len] + [None] + retained_seqs[cut:]
        state.boundary_seq = candidate
        state.summary = summary
        state.compaction_created_at = row.created_at
        await self._publish(state, CompactionEndEvent())

    async def _generate_summary(self, previous_summary, segment: list) -> str:
        """直调当前模型生成摘要(不走 agent_loop,避免递归触发 before_request)。"""
        parts: list[str] = []
        finish_reason = None
        async for event in self._llm.stream(comp.build_summary_messages(previous_summary, segment), []):
            if isinstance(event, TextDelta):
                parts.append(event.content)
            elif isinstance(event, Finish):
                finish_reason = event.reason
        if finish_reason == "length":
            raise ValueError("summary generation hit the token cap and is incomplete")
        summary = "".join(parts).strip()
        if not summary:
            raise ValueError("summary generation returned empty text")
        return summary

    async def subscribe(self, run_id: str, after_seq: int = 0) -> AsyncIterator[tuple[int, AgentEvent]]:
        """按游标重放再转实时;只有 DB 确认终局且没有终局帧才补发。"""
        if self._redis is not None:
            async for item in self._read_stream(run_id, after_seq):
                yield item
            return
        state = self._runs.get(run_id)
        if state is None:
            async with self._factory() as s:
                run = await store.get_run(s, run_id)
            if run is None:
                raise RunNotFound("run not found")
            yield after_seq + 1, self._synthetic(run)
            return
        cursor = after_seq  # 已读事件数;buffer 下标 = seq - 1
        while True:
            async with state.condition:
                while len(state.buffer) <= cursor and not state.finished:
                    await state.condition.wait()
                if len(state.buffer) <= cursor:
                    return  # 已终局且读完尾部
                seq, event = state.buffer[cursor]
                cursor += 1
            yield seq, event

    async def _read_stream(self, run_id: str, cursor: int) -> AsyncIterator[tuple[int, AgentEvent]]:
        key = f"run:events:{run_id}"
        while True:
            try:
                # XREAD 本身会先返回游标后的存量,没有数据才阻塞;有限等待以发现 reaper 写入的终局。
                rows = await self._redis.xread({key: f"{cursor}-0"}, count=128, block=1000)
                if rows:
                    for entry_id, fields in rows[0][1]:
                        cursor = int(entry_id[:-2])  # 写入 ID 固定为 seq-0,兼容 bytes/str
                        event = decode_event(next(iter(fields.values())))
                        yield cursor, event
                        if isinstance(event, (DoneEvent, CancelledEvent, ErrorEvent)):
                            return
                    continue
                async with self._factory() as s:
                    run = await store.get_run(s, run_id)
                if run is None:
                    raise RunNotFound("run not found")
                if run.status == "running":
                    continue
                # BLOCK 超时到查库间可能刚好写入尾部;已读过终局也不能重复合成。
                tail = await self._redis.xrevrange(key, count=1)
                if tail:
                    entry_id, fields = tail[0]
                    last_seq = int(entry_id[:-2])
                    if last_seq > cursor:
                        continue
                    if last_seq < cursor or isinstance(decode_event(next(iter(fields.values()))), (DoneEvent, CancelledEvent, ErrorEvent)):
                        return
                yield cursor + 1, self._synthetic(run)
                return
            except (RedisError, OSError, KeyError, TypeError, ValueError) as exc:
                logger.warning("run stream read failed for %s", run_id, exc_info=True)
                async with self._factory() as s:
                    run = await store.get_run(s, run_id)
                if run is not None and run.status != "running":
                    yield cursor + 1, self._synthetic(run)
                    return
                raise RunSetupFailed(_STREAM_UNAVAILABLE) from exc

    async def start(self) -> None:
        if self._redis is not None and self._cancel_listener is None:
            self._cancel_listener = asyncio.create_task(self._listen_for_cancels())

    async def _listen_for_cancels(self) -> None:
        while not self._shutting_down:
            try:
                async with self._redis.pubsub() as sub:
                    await sub.subscribe(f"run:cancel:{self._instance_id}")
                    async for msg in sub.listen():
                        if msg["type"] != "message":
                            continue
                        command = json.loads(msg["data"])
                        state = self._runs.get(command["run_id"])
                        if state and state.user_id == command["user_id"]:
                            self._request_cancel(state, command["suppress_idle_wakeup"])
            except Exception:
                logger.warning("run cancel listener disconnected; retrying", exc_info=True)
                await asyncio.sleep(1)

    def _request_cancel(self, state: RunState, suppress_idle_wakeup: bool) -> asyncio.Task:
        state.suppress_idle_wakeup |= suppress_idle_wakeup
        if state.cancel_task is None:
            if state.task is not None and state.finish_task is None and not state.writing:
                state.task.cancel()
            # 不阻塞其他 run 的指令;请求端断连也必须完成收尾。
            state.cancel_task = asyncio.create_task(self._wait_for_cancel(state))
        return state.cancel_task

    async def _wait_for_cancel(self, state: RunState) -> None:
        try:
            if state.task is not None:
                await asyncio.gather(state.task, return_exceptions=True)
            if state.finish_task is not None:
                await asyncio.shield(state.finish_task)
            elif not state.finished:
                # _execute 在进入 try 之前被取消时,由持有句柄的属主补做终局。
                await self._finish_and_publish(state, "cancelled", CancelledEvent())
        except Exception:
            logger.exception("failed to finalize cancelled run %s", state.run_id)

    async def cancel(self, user_id: str, run_id: str) -> str:
        return await self.cancel_and_wait(user_id, run_id)

    async def cancel_and_wait(self, user_id: str, run_id: str, *, suppress_idle_wakeup: bool = False) -> str:
        """本地只取消一次,远端按属主重发;属主处理取消时不再取会话锁,避免删除时互等。"""
        try:
            async with asyncio.timeout(_CANCEL_TIMEOUT):
                while True:
                    state = self._runs.get(run_id)
                    if state is not None:
                        if state.user_id != user_id:
                            raise RunNotFound("run not found")
                        await asyncio.shield(self._request_cancel(state, suppress_idle_wakeup))
                        if state.final_status:
                            return state.final_status
                    async with self._factory() as s:
                        owned = await store.get_owned_run(s, user_id, run_id)
                    if owned is None:
                        raise RunNotFound("run not found")
                    run, _ = owned
                    if run.status != "running":
                        return run.status
                    if self._redis is None or not run.owner_instance_id:
                        raise RunSetupFailed(_CANCEL_UNCONFIRMED)
                    # Pub/Sub 不是回执。覆盖监听重连、DB commit 到本地注册的短窗口。
                    await self._redis.publish(f"run:cancel:{run.owner_instance_id}", json.dumps({
                        "run_id": run.id, "user_id": user_id, "suppress_idle_wakeup": suppress_idle_wakeup,
                    }))
                    await asyncio.sleep(0.1)
        except (RedisError, OSError) as exc:
            logger.warning("run cancellation unconfirmed for %s", run_id, exc_info=True)
            raise RunSetupFailed(_CANCEL_UNCONFIRMED) from exc

    async def delete_session(self, user_id: str, session_id: str, *, draft_run_id: str | None = None) -> None:
        """按 session_id 串行删除会话:与 start_run / start_wakeup_run 互斥,先停活跃 run 与后台任务再删库。"""
        async with self._session_lock(session_id) as lease:
            async with self._factory() as s:
                sess = await store.get_owned_session(s, user_id, session_id)
                if sess is None or sess.id != session_id:
                    raise RunNotFound("session not found")
                runs = await store.list_runs(s, session_id)
                if draft_run_id and [r.id for r in runs] != [draft_run_id]:
                    return
                running_ids = [r.id for r in runs if r.status == "running"]
            active_id = self._active_by_session.get(session_id)
            if active_id is not None and active_id not in running_ids:
                running_ids.append(active_id)
            for run_id in running_ids:
                await self.cancel_and_wait(user_id=user_id, run_id=run_id, suppress_idle_wakeup=True)
            if self._task_manager is not None:
                await self._task_manager.cancel_session_tasks(session_id)
            async with self._factory() as s:
                await self._lock_session_row(s, session_id, user_id, lease)
                if await store.has_running_run(s, session_id):
                    raise RunConflict("会话有新的生成任务，请刷新后重试。")
                await store.delete_session(s, user_id, session_id)

    async def shutdown(self, timeout: float = 10.0) -> None:
        """优雅停机:拒接新 run → 取消本机活跃 run 并等收尾(AGENTS.md 回写/落库/广播) → DB 兜底清本实例残留。"""
        self._shutting_down = True
        if self._starting:
            _, pending = await asyncio.wait(self._starting.copy(), timeout=timeout)
            if pending:
                logger.warning("timed out waiting for %d in-flight run starts", len(pending))
        if self._cancel_listener is not None:
            self._cancel_listener.cancel()
            await asyncio.gather(self._cancel_listener, return_exceptions=True)
            self._cancel_listener = None
        states = list(self._runs.values())
        for state in states:
            state.suppress_idle_wakeup = True
            state.shutdown_requested = True
            if state.task is not None and not state.task.done() and not state.writing:
                state.task.cancel()
        tasks = [s.task for s in states if s.task is not None]
        if tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*tasks, return_exceptions=True), timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning("timed out waiting for %d active runs to stop on shutdown", len(tasks))
        finish_tasks = [s.finish_task for s in states if s.finish_task is not None and not s.finish_task.done()]
        if finish_tasks:
            try:
                await asyncio.wait_for(asyncio.gather(*finish_tasks, return_exceptions=True), timeout=timeout)
            except asyncio.TimeoutError:
                logger.warning("timed out waiting for %d run finish tasks on shutdown", len(finish_tasks))
        unfinished = [s for s in states if not s.finished]
        if unfinished:
            try:
                await asyncio.wait_for(
                    asyncio.gather(
                        *(
                            self._finish_and_publish(
                                s, "interrupted", ErrorEvent(message="server shutdown"), error="server shutdown"
                            )
                            for s in unfinished
                        ),
                        return_exceptions=True,
                    ),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                logger.warning("timed out finalizing %d unfinished runs on shutdown", len(unfinished))
        if self._instance_id:
            try:
                async with self._factory() as s:
                    await store.interrupt_instance_runs(s, self._instance_id, error="server shutdown")
            except Exception:
                logger.exception("failed to sweep own running runs on shutdown for %s", self._instance_id)

    async def _execute(self, state: RunState, messages: list, seqs: list) -> None:
        """后台 task 主体:消费 agent_loop(消息经回调逐条落库),编号入缓冲;终局只翻状态再广播。"""
        state.messages = messages
        state.seqs = list(seqs)
        try:
            async with aclosing(
                agent_loop(
                    messages, self._llm, state.registry or self._registry,
                    on_message=lambda message, usage_tokens=None: self._persist_message(state, message, usage_tokens),
                    before_request=lambda msgs: self._before_request(state, msgs),
                )
            ) as stream:
                async for event in stream:
                    if isinstance(event, DoneEvent):
                        await self._finish_and_publish(state, "completed", event)
                        return
                    if isinstance(event, ErrorEvent):
                        await self._finish_and_publish(state, "failed", event, error=event.message)
                        return
                    await self._publish(state, event)
        except _RunRevoked:
            # 终局由 DB 的胜方决定,缺帧由订阅方按 Stream 尾号补,旧属主不得再发一帧。
            state.finished = True
            self._unregister(state)
        except asyncio.CancelledError:
            # CancelledError 是 BaseException,不会被 loop 的 except Exception 吞掉;
            # 终局走独立 shielded finish_task,即使外部再次 cancel 也不会打断落库与广播。
            if state.shutdown_requested:
                await self._finish_and_publish(
                    state, "interrupted", ErrorEvent(message="server shutdown"), error="server shutdown"
                )
            else:
                await self._finish_and_publish(state, "cancelled", CancelledEvent())
        except Exception as e:  # agent_loop 通常已把异常转 ErrorEvent,这里是最后防线
            await self._finish_and_publish(
                state, "failed", ErrorEvent(message=f"agent loop failed: {e}"), error=str(e)
            )

    async def _publish(self, state: RunState, event: AgentEvent) -> None:
        if self._redis is not None:
            key = f"run:events:{state.run_id}"
            try:
                async with self._run_write(state), self._redis.pipeline(transaction=True) as pipe:
                    state.event_seq += 1
                    pipe.xadd(key, {"event": encode_event(event)}, id=f"{state.event_seq}-0")
                    pipe.expire(key, _EVENT_TTL_SECONDS)
                    async with asyncio.timeout(3):
                        await pipe.execute()
            except (RedisError, OSError) as exc:
                logger.warning("run stream publish failed for %s", state.run_id, exc_info=True)
                if not state.finished:  # 终局已在 DB,读端会补发
                    raise RunSetupFailed(_STREAM_UNAVAILABLE) from exc
            return
        async with state.condition:
            state.buffer.append((len(state.buffer) + 1, event))
            state.condition.notify_all()

    async def _finish_and_publish(self, state: RunState, status: str, event: AgentEvent, error=None) -> None:
        """终局入口:同一 run 只创建一次独立收尾 task 并 shield 等待(第一终局者胜)。"""
        if state.finish_task is None:
            state.finish_task = asyncio.create_task(
                self._do_finish_and_publish(state, status, event, error)
            )
        await asyncio.shield(state.finish_task)

    async def _commit_terminal(self, state: RunState, status: str, error):
        # 心跳健康时 reaper 不会接管。短暂写库失败必须保留唯一收尾任务和句柄,直到确认终局。
        delay = 0.1
        while True:
            try:
                async with self._factory() as s:
                    if await store.finish_run(s, state.run_id, status, error=error):
                        return True, None
                    return False, await store.get_run(s, state.run_id)
            except Exception:
                if self._shutting_down:
                    raise  # shutdown 还会按本实例清扫
                logger.exception("retrying terminal commit for run %s", state.run_id)
                await asyncio.sleep(delay)
                delay = min(5, delay * 2)

    def _unregister(self, state: RunState) -> None:
        self._runs.pop(state.run_id, None)
        if self._active_by_session.get(state.session_id) == state.run_id:
            self._active_by_session.pop(state.session_id, None)

    async def _do_finish_and_publish(self, state: RunState, status: str, event: AgentEvent, error=None) -> None:
        """终局执行体:回写 AGENTS.md → 条件更新 DB → hook → 广播终局并摘注册表。"""
        published = False
        try:
            # AGENTS.md 回写必须在翻状态/摘注册表前完成,避免下一 run 在旧回写落定前启动;
            # sync_up 内部已吞失败留脏待补交,这里兜底保证终局不被回写拖死
            if state.agents_md_workspace is not None:
                try:
                    await sync_agents_md_up(
                        state.agents_md_workspace, self._storage, self._factory,
                        state.agents_md_agent_id, state.agents_md_base_hash, state.agents_md_remote_hash,
                    )
                except Exception:
                    logger.exception("agents_md sync_up failed for run %s", state.run_id)
            won, run = await self._commit_terminal(state, status, error)
            if not won:
                if run is None:
                    return  # 并发删除,没有本地终局可发布
                status = run.status
                event = self._synthetic(run)
            else:
                # 终局已落库、终局事件发布前同步登记;handler 只许毫秒级登记,失败不改终局
                await self._hooks.emit(HookEvent.RUN_DONE, RunDoneContext(
                    user_id=state.user_id, agent_id=state.agent_id, session_id=state.session_id,
                    run_id=state.run_id, status=status, error=error, prompt=state.prompt,
                    messages=state.messages,
                ))
            state.finished = True
            state.final_status = status
            await self._publish(state, event)
            published = True
        finally:
            if not published:
                # 落库/hook 意外失败时也要唤醒订阅者并摘表,避免订阅端死等转圈
                async with state.condition:
                    state.finished = True
                    state.condition.notify_all()
            self._unregister(state)
        if self._task_manager is not None and not state.suppress_idle_wakeup:
            asyncio.create_task(self._task_manager.on_session_idle(state.session_id))

    @staticmethod
    def _synthetic(run) -> AgentEvent:
        """已终局 run 的合成终局事件(重订阅时用,seq 由调用方给 after_seq+1)。"""
        if run.status == "running":
            raise RunSetupFailed(_STREAM_UNAVAILABLE)
        if run.status == "completed":
            return DoneEvent()
        if run.status == "cancelled":
            return CancelledEvent()
        return ErrorEvent(message=run.error or run.status)
