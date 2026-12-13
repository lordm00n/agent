"""App factory:装配路由与依赖,不含业务逻辑。"""

from contextlib import asynccontextmanager

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker

from server.agent.hooks import HookRegistry
from server.agent.runner import RunManager
from server.agent.tasks import BackgroundTaskManager
from server.api.routes import agents, auth, local, sessions, skills, tasks
from server.auth.sessions import RedisSessionStore
from server.db import tasks as task_store
from server.db.base import make_engine, make_session_factory
from server.llm.openai_client import OpenAIClient
from server.settings import Settings, load_settings
from server.storage.s3 import S3ObjectStorage
from server.tools.builtin import default_registry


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
) -> FastAPI:
    """Wire the app; llm/registry/session_factory/sessions_store/sandbox_manager/storage/hook_registry injectable for tests."""
    settings = settings or load_settings()
    if session_factory is None:
        session_factory = make_session_factory(make_engine(settings.database_url))
    @asynccontextmanager
    async def _lifespan(app_inst: FastAPI):
        async with app_inst.state.session_factory() as s:
            await task_store.interrupt_stale_tasks(s)
        try:
            yield
        finally:
            await app_inst.state.task_manager.shutdown()

    app = FastAPI(title="agent", lifespan=_lifespan)
    app.state.llm = llm or OpenAIClient(settings)
    app.state.registry = registry
    app.state.session_factory = session_factory
    app.state.storage = storage if storage is not None else _default_storage(settings)
    app.state.settings = settings
    app.state.hook_registry = hook_registry if hook_registry is not None else HookRegistry()
    app.state.task_manager = BackgroundTaskManager(session_factory=session_factory)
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
    )
    app.state.sessions = sessions_store or RedisSessionStore.from_url(settings.redis_url)
    app.state.workspace_root = settings.workspace_root
    app.include_router(auth.router)
    app.include_router(agents.router)
    app.include_router(sessions.router)
    app.include_router(tasks.router)
    app.include_router(skills.router)
    app.include_router(local.router)
    return app
