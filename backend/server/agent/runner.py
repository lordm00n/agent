"""RunManager:在会话锁内启动并注册 run,由属主执行 agent_loop 并以 DB CAS 确认终局。

启动准备见 run_start,消息和压缩见 run_context,事件重放见 run_stream,取消和停机见 run_control。
"""

import asyncio
import logging
import os
from collections.abc import AsyncIterator
from contextlib import aclosing, asynccontextmanager

from redis.exceptions import RedisError
from sqlalchemy.exc import SQLAlchemyError

from server.agent.agents_md import sync_up as sync_agents_md_up
from server.agent.context import task_result_message, user_message
from server.agent.events import AgentEvent, CancelledEvent, DoneEvent, ErrorEvent, ToolMetaEvent
from server.agent.hooks import BeforeSessionStartContext, HookEvent, HookRegistry, RunDoneContext
from server.agent.loop import agent_loop, is_max_turns_error
from server.agent.run_context import RunContext
from server.agent.run_control import RunControl
from server.agent.run_lease import session_lease
from server.agent.run_start import PreparedWorkspace, RunSetup, derive_title, prepare_workspace, user_setup, wakeup_setup
from server.agent.run_state import RunBadRequest, RunConflict, RunNotFound, RunSetupFailed, RunState
from server.agent.run_stream import RunStream, terminal_event
from server.db import attachments as att_store
from server.db import sessions as store
from server.db import tasks as task_store
from server.db.messages import RunInactive
from server.db.models import ChatSession, Run
from server.db.session_lock import SessionLockConflict, locked_session, retry_lock_conflicts
from server.sandbox.manager import SandboxManager, local_sandbox_manager
from server.settings import load_settings
from server.skills.expand import expand_skill_commands
from server.telemetry import trace_run
from server.tools.builtin import build_registry
from server.tools.dispatcher import ExecutionContext

__all__ = [
    "RunManager", "RunState", "RunNotFound", "RunBadRequest", "RunConflict", "RunSetupFailed", "derive_title",
]

logger = logging.getLogger(__name__)

_SESSION_LEASE_SECONDS = 30
_CANCEL_TIMEOUT = 5


class _RunRevoked(asyncio.CancelledError):
    """reaper 或删除已收回执行权;穿过 agent_loop 的异常围栏,不再尝试翻库。"""


class RunManager:
    """每实例一份;只有直接构造且未注入 Redis 时使用单机缓冲和锁。"""

    def __init__(
        self, session_factory, llm, registry=None, workspace_root: str | None = None, model: str = "gpt-4o-mini",
        compaction_profile=None, sandbox_manager=None, storage=None, settings=None, hooks=None, task_manager=None,
        *, instance_id: str = "", redis_client=None, a2a_http_client_factory=None, attachment_store=None,
    ):
        self._factory = session_factory
        self._llm = llm
        self._instance_id = instance_id
        self._redis = redis_client
        self._a2a_http_client_factory = a2a_http_client_factory
        self._attachment_store = attachment_store
        self._starting: set[asyncio.Future] = set()
        self._preparing: set[asyncio.Task] = set()
        self._hooks = hooks if hooks is not None else HookRegistry()
        self._task_manager = task_manager
        self._registry = registry
        self._model = model
        self._compaction_profile = compaction_profile
        self._storage = storage
        if sandbox_manager is None:
            settings = settings or load_settings()
            if settings.sandbox_local_simulation:
                root = os.path.join(workspace_root or settings.workspace_root, ".sandbox-sessions")
                sandbox_manager = local_sandbox_manager(settings, root)
            else:
                sandbox_manager = SandboxManager(settings)
        self._settings = settings
        self._sandbox_manager = sandbox_manager
        self._local_enabled = settings is not None and settings.local_mode_enabled
        self._runs: dict[str, RunState] = {}
        self._subagent_runs: dict[str, RunState] = {}
        self._active_by_session: dict[str, str] = {}
        self._start_locks: dict[str, asyncio.Lock] = {}
        self._start_lock_refs: dict[str, int] = {}
        self._stream = RunStream(session_factory, redis_client, self._run_write)
        self._control = RunControl(session_factory, redis_client, instance_id, self._runs, self._finish_and_publish)
        if task_manager is not None:
            task_manager.bind_wakeup(self.start_wakeup_run)
            task_manager.bind_subagent_runtime(
                model=self._model,
                compaction_profile=self._compaction_profile,
                register_state=self._register_subagent_state,
                unregister_state=self._unregister_subagent_state,
            )

    def _register_subagent_state(self, state: RunState) -> None:
        self._subagent_runs[state.run_id] = state

    def _unregister_subagent_state(self, run_id: str) -> None:
        self._subagent_runs.pop(run_id, None)

    async def start(self) -> None:
        await self._control.start()

    async def shutdown(self, timeout: float = 10.0) -> None:
        # 取消尚在准备的启动;进入建 run 事务后必须等注册或补偿完成。
        for task in self._preparing:
            task.cancel()
        await self._control.shutdown(self._starting, timeout)
        if isinstance(self._sandbox_manager, SandboxManager):
            await self._sandbox_manager.close()

    async def subscribe(self, run_id: str, after_seq: int = 0) -> AsyncIterator[tuple[int, AgentEvent]]:
        """按游标重放再转实时;断开订阅不取消后台执行(兼容主 Run 与 SubAgent 子 Run)。"""
        local = self._runs.get(run_id) or self._subagent_runs.get(run_id)
        async for item in self._stream.subscribe(run_id, after_seq, local):
            yield item

    async def cancel(self, user_id: str, run_id: str) -> str:
        status, _ = await self.cancel_with_details(user_id, run_id)
        return status

    async def cancel_with_details(self, user_id: str, run_id: str) -> tuple[str, dict | None]:
        """显式停止父 Run:若本次将其终局为 cancelled,则级联取消本轮所有存活后台任务并返回摘要。"""
        async with self._factory() as s:
            owned = await store.get_owned_run(s, user_id, run_id)
        if owned is None:
            raise RunNotFound("run not found")
        session_id = owned[0].session_id
        status = await self.cancel_and_wait(user_id, run_id, suppress_idle_wakeup=True)
        cascade = None
        if status == "cancelled" and self._task_manager is not None:
            cascade = await self._task_manager.cancel_run_tasks(session_id, run_id)
        return status, cascade

    async def cancel_and_wait(self, user_id: str, run_id: str, *, suppress_idle_wakeup: bool = False) -> str:
        return await self._control.cancel_and_wait(
            user_id, run_id, suppress_idle_wakeup=suppress_idle_wakeup, timeout=_CANCEL_TIMEOUT,
        )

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
        # 等待者先计数,保证有人持有或等待时锁不被删表。等待中取消也必须归还引用。
        lock = self._start_locks.setdefault(session_id, asyncio.Lock())
        self._start_lock_refs[session_id] = self._start_lock_refs.get(session_id, 0) + 1
        try:
            async with lock:
                yield None
        finally:
            self._start_lock_refs[session_id] -= 1
            if not self._start_lock_refs[session_id]:
                del self._start_lock_refs[session_id]
                del self._start_locks[session_id]

    async def _check_lease(self, lease) -> None:
        if self._control.shutting_down:
            raise RunSetupFailed("server is shutting down")
        # 长准备结束、写库前再次核对 token,防事件循环暂停期间租约被接替。
        if lease is not None:
            await lease.reacquire()

    @asynccontextmanager
    async def _start_guard(self, session_id: str, *, wakeup: bool = False):
        if self._control.shutting_down:
            raise RunSetupFailed("server is shutting down")
        task = asyncio.current_task()
        done = asyncio.get_running_loop().create_future()
        self._starting.add(done)
        try:
            async with self._session_lock(session_id) as lease:
                self._preparing.add(task)
                yield lease
        except asyncio.CancelledError:
            if not self._control.shutting_down or task not in self._preparing:
                raise
            if not wakeup:
                raise RunSetupFailed("服务正在重启，请稍后重试。") from None
        finally:
            self._preparing.discard(task)
            done.set_result(None)
            self._starting.remove(done)

    @asynccontextmanager
    async def _locked_session_row(self, s, session_id: str, user_id: str, lease):
        # Redis 租约覆盖长准备;真正写入前锁住同一会话行到 commit,防验租后暂停被另一实例接替。
        async with locked_session(s, session_id, user_id):
            await self._check_lease(lease)
            yield

    async def start_run(
        self,
        user_id: str,
        agent_id: str,
        session_id: str | None,
        content: str,
        mode: str = "sandbox",
        workspace_dir: str | None = None,
        *,
        model: str | None = None,
        attachment_ids: list[str] | None = None,
        trigger: str = "user",
        parent_session_id: str | None = None,
        parent_agent_id: str | None = None,
        call_depth: int = 0,
        parent_trace_ctx: object = None,
    ):
        """校验归属/串行 → 准备工作区 → 建 run → 后台 task。返回 (session_id, run_id)。"""
        # 显式传入未知模型在拿锁/准备沙箱前即快速失败(400)。
        if model is not None:
            self._resolve_model(model)
        out_session_id = session_id if session_id is not None else ChatSession.new_id()
        started = None
        try:
            async with self._start_guard(out_session_id) as lease:
                if self._control.shutting_down:
                    raise RunSetupFailed("server is shutting down")
                async with self._factory() as s:
                    setup = await user_setup(
                        s, user_id=user_id, agent_id=agent_id, session_id=session_id, out_session_id=out_session_id,
                        mode=mode, workspace_dir=workspace_dir, active_by_session=self._active_by_session,
                        local_enabled=self._local_enabled, trigger=trigger,
                        parent_session_id=parent_session_id, parent_agent_id=parent_agent_id,
                        call_depth=call_depth, attachment_ids=attachment_ids,
                    )
                async with setup.workspace_lease:
                    started = await self._start_run_locked(
                        setup, content, lease, requested_model=model,
                        attachment_ids=attachment_ids, parent_trace_ctx=parent_trace_ctx,
                    )
            return started
        except asyncio.CancelledError:
            if started is not None:  # 注册后等待 Redis 解锁时断连,路由还拿不到 ID
                await self.discard_start(user_id, *started, draft=session_id is None)
            raise

    def _model_supports_image(self, model_id: str) -> bool:
        if self._settings is not None:
            cfg = self._settings.models.get(model_id)
            if cfg is not None:
                return cfg.supports_image
            return "image" in self._settings.input_modalities
        return False

    def _resolve_model(self, requested: str | None, *, session_model: str | None = None):
        """解析本轮实际使用的 (model_id, upstream_model, compaction_profile, llm)。"""
        models = self._settings.models if self._settings is not None else {}
        default_id = (self._settings.default_model if self._settings is not None and self._settings.default_model else self._model)

        def _for_id(model_id: str):
            llm = self._llm.for_model(model_id) if hasattr(self._llm, "for_model") else self._llm
            if model_id == default_id:
                return default_id, self._model, self._compaction_profile, llm
            cfg = models[model_id]
            return cfg.id, cfg.upstream_model, cfg.compaction_profile, llm

        if requested is not None:
            if models:
                if requested not in models:
                    raise RunBadRequest(f"模型 {requested!r} 不可用，请刷新模型列表后重新选择。")
                if not models[requested].supports_tools:
                    raise RunBadRequest(f"模型 {requested!r} 不支持工具调用，不能作为对话主模型。")
                return _for_id(requested)
            if requested != default_id:
                raise RunBadRequest(f"模型 {requested!r} 不可用，请刷新模型列表后重新选择。")
            return default_id, self._model, self._compaction_profile, self._llm

        if session_model and session_model in models and models[session_model].supports_tools:
            return _for_id(session_model)

        return default_id, self._model, self._compaction_profile, self._llm

    async def _prepare_workspace(self, setup: RunSetup) -> PreparedWorkspace:
        return await prepare_workspace(
            setup, session_factory=self._factory, sandbox_manager=self._sandbox_manager, storage=self._storage,
            local_enabled=self._local_enabled,
        )

    def _registry_for(
        self, setup: RunSetup, prepared: PreparedWorkspace, run_id: str, *, llm=None, model_supports_image: bool = False,
    ):
        async def _publish_tool_meta(tool_call_id: str, meta: dict) -> None:
            state = self._runs.get(run_id)
            if state is not None and not state.finished:
                await self._stream.publish(state, ToolMetaEvent(id=tool_call_id, meta=meta))

        return self._registry or build_registry(
            prepared.workspace, prepared.catalog,
            ExecutionContext(
                user_id=setup.user_id, agent_id=setup.agent_id, session_id=setup.session_id,
                run_id=run_id, mode=setup.mode, trigger=setup.trigger, call_depth=setup.call_depth,
                workspace=prepared.workspace, task_manager=self._task_manager,
                sandbox_handle=prepared.sandbox_handle, on_tool_meta=_publish_tool_meta,
                orchestration_targets=setup.orchestration_targets,
                settings=self._settings,
                a2a_http_client_factory=self._a2a_http_client_factory,
                redis_client=self._redis,
                llm=llm if llm is not None else self._llm,
                agents_md_text=prepared.agents_md_text,
                catalog=prepared.catalog,
                session_factory=self._factory,
                attachment_store=self._attachment_store,
                model_supports_image=model_supports_image,
            ),
        )

    async def _start_run_locked(
        self,
        setup: RunSetup,
        content: str,
        lease,
        *,
        requested_model: str | None = None,
        attachment_ids: list[str] | None = None,
        parent_trace_ctx=None,
    ) -> tuple[str, str]:
        sid = setup.session_id
        session_model = (setup.session.meta or {}).get("model") if setup.session is not None else None
        model_id, upstream_model, compaction_profile, run_llm = self._resolve_model(
            requested_model, session_model=session_model,
        )
        prepared = await self._prepare_workspace(setup)
        expanded = expand_skill_commands(content, prepared.catalog) if content else ""
        prefix = prepared.system_prefix()
        first_user = user_message(expanded)
        run_id = Run.new_id()
        if setup.session is None:
            messages = prefix + [first_user]
            # hook 只改内存;与 session 同事务落库,session 行本身即"只注入一次"标记
            await self._hooks.emit(HookEvent.BEFORE_SESSION_START, BeforeSessionStartContext(
                user_id=setup.user_id, agent_id=setup.agent_id, session_id=sid, prompt=content, messages=messages,
            ))
        registry = self._registry_for(
            setup, prepared, run_id, llm=run_llm, model_supports_image=self._model_supports_image(model_id),
        )
        await self._check_lease(lease)
        self._preparing.discard(asyncio.current_task())
        try:
            initial_seqs: list[int] = []
            async with self._factory() as s:
                if setup.session is not None:
                    async with self._locked_session_row(s, sid, setup.user_id, lease):
                        undelivered = await task_store.list_undelivered_terminal_tasks(s, sid)
                        await prepared.stage_records(s, setup)
                    initial_msgs = [task_result_message(undelivered), first_user] if undelivered else [first_user]
                    run = await store.create_run(
                        s, setup.session, prompt=content, initial_messages=initial_msgs,
                        model=model_id,
                        trigger=setup.trigger, deliver_task_ids=[t.id for t in undelivered] or None,
                        run_id=run_id, owner_instance_id=self._instance_id, seqs_out=initial_seqs,
                        bind_attachment_ids=attachment_ids,
                    )
                    messages = prefix + setup.history + initial_msgs
                else:
                    await prepared.stage_records(s, setup)
                    _, run = await store.create_session_and_run(
                        s, user_id=setup.user_id, agent_id=setup.agent_id, session_id=sid,
                        title=derive_title(content, has_attachments=bool(attachment_ids)),
                        prompt=content, initial_messages=messages[len(prefix):],
                        mode=setup.mode, workspace_dir=setup.workspace_dir,
                        model=model_id,
                        trigger=setup.trigger, parent_session_id=setup.parent_session_id,
                        parent_agent_id=setup.parent_agent_id,
                        run_id=run_id, owner_instance_id=self._instance_id, seqs_out=initial_seqs,
                        bind_attachment_ids=attachment_ids,
                    )
            # commit/close 后到注册之间不能再有 await,否则可能留下没有执行句柄的 running 行。
            self._register_and_launch(
                setup=setup, prepared=prepared, run_id=run.id, prompt=content, registry=registry,
                messages=messages, seqs=[None] * len(prefix) + setup.history_seqs + initial_seqs,
                model=upstream_model, compaction_profile=compaction_profile, llm=run_llm,
                parent_trace_ctx=parent_trace_ctx,
            )
        except att_store.AttachmentBindError as exc:
            raise RunBadRequest(str(exc)) from exc
        except store.SessionGone as exc:
            raise RunNotFound(str(exc)) from exc
        except store.SessionBusy as exc:
            raise RunConflict(str(exc)) from exc
        except BaseException as exc:
            await setup.cleanup_unregistered_run(self._factory, run_id)
            if isinstance(exc, SQLAlchemyError):
                logger.exception("run registration failed for session %s", sid)
                raise RunSetupFailed("暂时无法保存会话和工作区信息，请稍后重试。") from exc
            raise
        return sid, run.id

    @retry_lock_conflicts
    async def start_wakeup_run(self, session_id: str) -> str | None:
        """后台任务完成/失败后串行唤醒 Agent;忙或无待投递的完成/失败任务直接空返。"""
        if self._control.shutting_down or session_id in self._active_by_session:
            return None
        async with self._start_guard(session_id, wakeup=True) as lease:
            if self._control.shutting_down or session_id in self._active_by_session:
                return None
            async with self._factory() as s:
                setup = await wakeup_setup(s, session_id)
            if setup is None:
                return None
            async with setup.workspace_lease:
                return await self._start_wakeup_run_locked(setup, lease)

    async def _start_wakeup_run_locked(self, setup: RunSetup, lease) -> str | None:
        sid = setup.session_id
        session_model = (setup.session.meta or {}).get("model") if setup.session is not None else None
        _model_id, upstream_model, compaction_profile, run_llm = self._resolve_model(
            None, session_model=session_model,
        )
        prepared = await self._prepare_workspace(setup)
        prefix = prepared.system_prefix()
        await self._check_lease(lease)
        self._preparing.discard(asyncio.current_task())
        run_id = Run.new_id()
        try:
            initial_seqs: list[int] = []
            async with self._factory() as s:
                async with self._locked_session_row(s, sid, setup.user_id, lease):
                    if sid in self._active_by_session:
                        return None
                    # 同事务再次捞未投递任务,合并工作区准备期间刚完成的任务(过滤 sub_agent 静默终局)。
                    undelivered = await task_store.list_wakeup_eligible_tasks(s, sid, current=True)
                    if not any(t.status in ("completed", "failed") for t in undelivered):
                        return None
                    await prepared.stage_records(s, setup)
                tr_msg = task_result_message(undelivered)
                registry = self._registry_for(
                    setup, prepared, run_id, llm=run_llm, model_supports_image=self._model_supports_image(_model_id),
                )
                run = await store.create_run(
                    s, setup.session, prompt="", initial_messages=[tr_msg],
                    trigger="task_wakeup", deliver_task_ids=[t.id for t in undelivered],
                    run_id=run_id, owner_instance_id=self._instance_id, seqs_out=initial_seqs,
                )
            self._register_and_launch(
                setup=setup, prepared=prepared, run_id=run.id, prompt="", registry=registry,
                messages=prefix + setup.history + [tr_msg], seqs=[None] * len(prefix) + setup.history_seqs + initial_seqs,
                model=upstream_model, compaction_profile=compaction_profile, llm=run_llm,
            )
        except SessionLockConflict:
            raise  # 重新读取会话与未投递任务;重试耗尽由 BackgroundTaskManager 记录异常
        except (store.SessionGone, store.SessionBusy):
            # 其他实例已删除或抢先启动;事务已回滚,未投递任务留待会话空闲时处理。
            return None
        except BaseException:
            await setup.cleanup_unregistered_run(self._factory, run_id)
            raise
        return run.id

    def _register_and_launch(
        self, *, setup: RunSetup, prepared: PreparedWorkspace, run_id: str, prompt: str, messages: list,
        seqs: list, registry, model: str | None = None, compaction_profile=None, llm=None, parent_trace_ctx=None,
    ) -> RunState:
        """同步注册 RunState 并拉起后台 _execute task(无 await,紧贴 commit 调用)。"""
        if self._control.shutting_down:
            raise RunSetupFailed("server is shutting down")
        state = RunState(
            run_id=run_id, session_id=setup.session_id, user_id=setup.user_id, registry=registry,
            agent_id=setup.agent_id, trigger=setup.trigger, prompt=prompt, messages=messages, seqs=seqs,
            agents_md_workspace=prepared.workspace if prepared.sandbox_handle else None, agents_md_agent_id=setup.agent_id,
            agents_md_base_hash=prepared.agents_md_base, agents_md_remote_hash=prepared.agents_md_remote,
            model=model or self._model,
            compaction_profile=compaction_profile if model is not None else self._compaction_profile,
            llm=llm if llm is not None else self._llm,
            mode=setup.mode,
            parent_trace_ctx=parent_trace_ctx,
        )
        if setup.latest is not None:
            state.boundary_seq = setup.latest.boundary_seq
            state.summary = setup.latest.summary
            state.compaction_created_at = setup.latest.created_at
        self._runs[run_id] = state
        self._active_by_session[setup.session_id] = run_id
        state.task = asyncio.create_task(self._execute(state))
        # 会话锁只保护启动,工作区借用则随 run 保留至终局或属主失效。
        state.workspace_lease = setup.workspace_lease.pop_all()
        return state

    async def discard_start(self, user_id: str, session_id: str, run_id: str, *, draft: bool) -> None:
        """响应头交付前客户端断连:新建会话清草稿,已有会话只停本轮。"""
        state = self._runs.get(run_id)
        if state and state.user_id == user_id:
            # 此处一定是本机刚注册的 run,不能让 Redis 瞬断或客户端取消确认超时阻止真正的停机。
            await asyncio.shield(self._control.request_cancel(state, draft))
        if not draft:
            return
        for attempt in range(3):
            try:
                await self.delete_session(user_id, session_id, draft_run_id=run_id)
                return
            except (RunNotFound, RunConflict):
                return  # 已删或有新一轮,不再属于本次草稿
            except (RunSetupFailed, SessionLockConflict):
                logger.warning("draft cleanup failed for %s (attempt %d)", run_id, attempt + 1, exc_info=True)
                if attempt < 2:
                    await asyncio.sleep(0.1 * 2**attempt)

    async def delete_session(self, user_id: str, session_id: str, *, draft_run_id: str | None = None) -> None:
        """按 session_id 串行删除会话:与 start_run / start_wakeup_run 互斥,先停活跃 run 与后台任务再删库。"""
        async with self._session_lock(session_id) as lease:
            async with self._factory() as s:
                sess = await store.get_owned_session(s, user_id, session_id)
                if sess is None or sess.id != session_id or sess.trigger == "subagent":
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
                try:
                    async with self._locked_session_row(s, session_id, user_id, lease):
                        if await store.has_running_run(s, session_id, for_update=True):
                            raise RunConflict("会话有新的生成任务，请刷新后重试。")
                except store.SessionGone as exc:
                    raise RunNotFound(str(exc)) from exc
                await store.delete_session(s, user_id, session_id)

    async def _require_owner(self, s, state: RunState) -> None:
        if self._redis is None:
            return
        # 共享行锁持有到检查点提交或 XADD 完成;reaper 的 UPDATE 与本次写入只能有一个先发生。
        run = await store.lock_run_owner(s, state.run_id)
        if run is None or run.status != "running" or run.owner_instance_id != self._instance_id:
            if run is not None and run.status != "running":
                state.final_status = run.status
            raise _RunRevoked()

    @asynccontextmanager
    async def _run_write(self, state: RunState, *, message: bool = False):
        # 中断数据库游标可能使终局 CAS 等待自身未释放的读锁。仅将取消推迟到当前写事务结束。
        state.writing = True
        try:
            async with self._factory() as s:
                # 消息在 append_message 内先锁会话、再核验 run 属主,不能在这里逆序加锁。
                if not state.finished and not message:
                    await self._require_owner(s, state)
                yield s
        except (RunInactive, store.SessionGone) as exc:
            if isinstance(exc, RunInactive):
                state.final_status = exc.status
            raise _RunRevoked() from exc
        finally:
            state.writing = False
        if not state.finished and (state.cancel_task is not None or state.shutdown_requested):
            raise asyncio.CancelledError

    async def _execute(self, state: RunState) -> None:
        """消费 agent_loop;仅在终局落库后广播终局事件。"""
        registry = state.registry or self._registry
        run_llm = state.llm if state.llm is not None else self._llm
        run_model = state.model or self._model
        context = RunContext(
            state, session_factory=self._factory, llm=run_llm, model=run_model, registry=registry,
            profile=state.compaction_profile, run_write=self._run_write, publish=self._stream.publish,
            owner_instance_id=self._instance_id if self._redis is not None else None,
            task_manager=self._task_manager,
        )
        run_error: str | None = None
        with trace_run(state, mode=state.mode, parent_context=state.parent_trace_ctx) as run_trace:
            try:
                async with aclosing(
                    agent_loop(
                        state.messages, run_llm, registry,
                        on_message=context.persist_message, before_request=context.before_request,
                    )
                ) as stream:
                    async for event in stream:
                        if isinstance(event, DoneEvent):
                            await self._finish_and_publish(state, "completed", event)
                            return
                        if isinstance(event, ErrorEvent):
                            run_error = event.message
                            await self._finish_and_publish(state, "failed", event, error=event.message)
                            return
                        await self._stream.publish(state, event)
            except _RunRevoked:
                # 终局由 DB 的胜方决定,缺帧由订阅方按 Stream 尾号补,旧属主不得再发一帧。
                state.finished = True
                await self._unregister(state)
            except asyncio.CancelledError:
                if state.shutdown_requested:
                    run_error = "server shutdown"
                    await self._finish_and_publish(
                        state, "interrupted", ErrorEvent(message="server shutdown"), error="server shutdown"
                    )
                else:
                    await self._finish_and_publish(state, "cancelled", CancelledEvent())
            except Exception as e:  # agent_loop 通常已把异常转 ErrorEvent,这里是最后防线
                run_error = str(e)
                await self._finish_and_publish(
                    state, "failed", ErrorEvent(message=f"agent loop failed: {e}"), error=str(e)
                )
            finally:
                last_output = next(
                    (
                        m["content"]
                        for m in reversed(state.messages)
                        if m.get("role") == "assistant" and isinstance(m.get("content"), str) and m["content"].strip()
                    ),
                    None,
                )
                run_trace.finish(
                    state.final_status or ("failed" if run_error else "completed"),
                    error=run_error,
                    output=last_output,
                    max_turns_exceeded=is_max_turns_error(run_error),
                )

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
                if self._control.shutting_down:
                    raise  # shutdown 还会按本实例清扫
                logger.exception("retrying terminal commit for run %s", state.run_id)
                await asyncio.sleep(delay)
                delay = min(5, delay * 2)

    async def _unregister(self, state: RunState) -> None:
        self._runs.pop(state.run_id, None)
        if self._active_by_session.get(state.session_id) == state.run_id:
            self._active_by_session.pop(state.session_id, None)
        if state.workspace_lease is not None:
            await state.workspace_lease.aclose()

    async def _do_finish_and_publish(self, state: RunState, status: str, event: AgentEvent, error=None) -> None:
        """终局执行体:max_turns 停后台任务 → 回写 AGENTS.md → 条件更新 DB → hook → 广播终局并摘注册表。"""
        published = False
        if status == "cancelled":
            # 用户显式停止父 Run:不触发刚停完就立刻被后台任务唤醒
            state.suppress_idle_wakeup = True
        if status == "failed" and is_max_turns_error(error):
            # 触发 max_turns 失控保险丝:禁止随后被后台任务再次唤醒,并在释放 running 状态前停掉运行中的后台任务。
            state.suppress_idle_wakeup = True
            if self._task_manager is not None:
                try:
                    await self._task_manager.cancel_session_tasks(state.session_id)
                except Exception:
                    logger.warning("failed to cancel background tasks after max_turns for session %s", state.session_id, exc_info=True)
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
                event = terminal_event(run)
            else:
                # 终局已落库、终局事件发布前同步登记;handler 只许毫秒级登记,失败不改终局
                await self._hooks.emit(HookEvent.RUN_DONE, RunDoneContext(
                    user_id=state.user_id, agent_id=state.agent_id, session_id=state.session_id,
                    run_id=state.run_id, status=status, error=error, prompt=state.prompt,
                    messages=state.messages,
                ))
            state.finished = True
            state.final_status = status
            await self._stream.publish(state, event)
            published = True
        finally:
            if not published:
                # 落库/hook 意外失败时也要唤醒订阅者并摘表,避免订阅端死等转圈
                async with state.condition:
                    state.finished = True
                    state.condition.notify_all()
            await self._unregister(state)
        if self._task_manager is not None and not state.suppress_idle_wakeup:
            asyncio.create_task(self._task_manager.on_session_idle(state.session_id))
