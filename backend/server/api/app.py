"""App factory:装配路由与依赖,不含业务逻辑。"""

import asyncio
import logging
from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from redis.asyncio import from_url as redis_from_url
from sqlalchemy.ext.asyncio import async_sessionmaker

from server.agent.hooks import HookRegistry
from server.agent.runner import RunManager
from server.agent.tasks import BackgroundTaskManager, TaskUnavailable
from server.api.routes import a2a, agents, attachments, auth, health, local, models, sessions, skills, tasks
from server.attachments.store import AttachmentStore
from server.auth.sessions import RedisSessionStore
from server.db.base import make_engine, make_session_factory
from server.deadline import bounded
from server.liveness import InstanceLiveness, generate_instance_id
from server.llm.openai_client import OpenAIClient
from server.settings import Settings, load_settings
from server.storage.s3 import S3ObjectStorage
from server.telemetry import configure_telemetry, shutdown_telemetry

logger = logging.getLogger(__name__)
MANAGER_SHUTDOWN_SECONDS = 12  # manager 内部默认等 10 秒,另给 DB 兜底收尾时间


async def _shutdown_step(name, close, seconds=2) -> None:
    try:
        await bounded(close(), seconds)
    except Exception as exc:
        logger.error("shutdown failed: %s (%s)", name, type(exc).__name__)
        raise


def _default_storage(settings: Settings):
    """S3 必填配置齐全才建存储;缺失返回 None,skills/agents 接口明确报未配置。"""
    if settings.s3_access_key and settings.s3_secret_key and settings.s3_bucket and settings.s3_endpoint_url:
        return S3ObjectStorage(
            settings.s3_access_key,
            settings.s3_secret_key,
            settings.s3_bucket,
            settings.s3_endpoint_url,
            settings.s3_region,
            settings.s3_prefix,
        )
    return None


def create_app(
    llm=None,
    registry=None,
    settings: Settings | None = None,
    session_factory: async_sessionmaker | None = None,
    sessions_store=None,
    sandbox_manager=None,
    storage=None,
    hook_registry=None,
    redis_client=None,
    instance_id: str | None = None,
    a2a_http_client_factory=None,
    tracer_provider=None,
) -> FastAPI:
    """Wire the app; llm/registry/session_factory/sessions_store/sandbox_manager/storage/hook_registry/redis_client injectable for tests."""
    settings = settings or load_settings()
    owned_engine = None
    if session_factory is None:
        owned_engine = make_engine(settings.database_url, pool_options=settings.mysql_pool_options)
        session_factory = make_session_factory(owned_engine)
    owns_redis = redis_client is None
    shared_redis = redis_client if redis_client is not None else redis_from_url(settings.redis_url, socket_connect_timeout=2)
    resolved_instance_id = instance_id or generate_instance_id()
    telemetry_handle = configure_telemetry(
        settings.telemetry, instance_id=resolved_instance_id, tracer_provider=tracer_provider,
    )

    @asynccontextmanager
    async def _lifespan(app_inst: FastAPI):
        state = app_inst.state
        # 逆序清理:先停巡检,两类工作收尾后再撤心跳、刷 telemetry、关连接。启动或某步清理失败也继续。
        async with AsyncExitStack() as stack:
            if owned_engine is not None:
                stack.push_async_callback(_shutdown_step, "engine", owned_engine.dispose)
            if owns_redis:
                stack.push_async_callback(_shutdown_step, "redis", shared_redis.aclose)
            if llm is None:
                stack.push_async_callback(_shutdown_step, "llm", state.llm.aclose)
            if storage is None and state.storage is not None:
                stack.push_async_callback(_shutdown_step, "storage", state.storage.aclose)
            stack.push_async_callback(
                _shutdown_step, "telemetry", lambda: asyncio.to_thread(shutdown_telemetry, telemetry_handle),
            )
            stack.push_async_callback(_shutdown_step, "heartbeat", state.liveness.stop)
            stack.push_async_callback(_shutdown_step, "task_manager", state.task_manager.shutdown, MANAGER_SHUTDOWN_SECONDS)
            stack.push_async_callback(_shutdown_step, "run_manager", state.run_manager.shutdown, MANAGER_SHUTDOWN_SECONDS)
            stack.push_async_callback(_shutdown_step, "reaper", state.liveness.stop_reaper)
            try:
                await bounded(state.liveness.start(), 5)
                await bounded(state.run_manager.start(), 5)
                yield
            finally:
                state.stopping = True

    app = FastAPI(title="agent", lifespan=_lifespan)
    app.state.stopping = False
    app.state.instance_id = resolved_instance_id
    app.state.redis = shared_redis
    app.state.storage = storage if storage is not None else _default_storage(settings)
    app.state.attachment_store = AttachmentStore(app.state.storage) if app.state.storage is not None else None
    app.state.llm = llm if llm is not None else OpenAIClient(settings, attachment_store=app.state.attachment_store)
    app.state.registry = registry
    app.state.session_factory = session_factory
    app.state.settings = settings
    app.state.hook_registry = hook_registry if hook_registry is not None else HookRegistry()
    app.state.liveness = InstanceLiveness(
        session_factory=session_factory,
        redis_client=shared_redis,
        instance_id=resolved_instance_id,
    )
    app.state.task_manager = BackgroundTaskManager(
        session_factory=session_factory,
        instance_id=resolved_instance_id,
        redis_client=shared_redis,
    )

    @app.exception_handler(TaskUnavailable)
    async def task_unavailable(request, exc):
        return JSONResponse(status_code=503, content={"detail": str(exc)}, headers={"Retry-After": "1"})

    # RunManager 管活着的 run:每 run 现建绑沙箱的 registry(注入 registry 时固定用它);第一版不注册任何 hook handler
    app.state.run_manager = RunManager(
        session_factory=session_factory,
        llm=app.state.llm,
        registry=registry,
        workspace_root=settings.workspace_root,
        model=settings.model,
        compaction_profile=settings.compaction_profile,
        sandbox_manager=sandbox_manager,
        storage=app.state.storage,
        settings=settings,
        hooks=app.state.hook_registry,
        task_manager=app.state.task_manager,
        instance_id=resolved_instance_id,
        redis_client=shared_redis,
        a2a_http_client_factory=a2a_http_client_factory,
        attachment_store=app.state.attachment_store,
    )
    app.state.liveness.bind_wakeup(app.state.run_manager.start_wakeup_run)
    app.state.sessions = sessions_store or RedisSessionStore(shared_redis)
    app.state.workspace_root = settings.workspace_root
    app.include_router(health.router)
    app.include_router(auth.router)
    app.include_router(models.router)
    app.include_router(attachments.router)
    app.include_router(agents.router)
    app.include_router(sessions.router)
    app.include_router(tasks.router)
    app.include_router(skills.router)
    app.include_router(local.router)
    app.include_router(a2a.router)
    return app
