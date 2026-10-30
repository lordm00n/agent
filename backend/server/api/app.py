"""App factory:装配路由与依赖,不含业务逻辑。"""

from fastapi import FastAPI
from sqlalchemy.ext.asyncio import async_sessionmaker

from server.agent.runner import RunManager
from server.api.routes import agents, auth, sessions
from server.auth.sessions import RedisSessionStore
from server.db.base import make_engine, make_session_factory
from server.llm.openai_client import OpenAIClient
from server.settings import Settings, load_settings
from server.tools.builtin import default_registry


def create_app(
    llm=None,
    registry=None,
    settings: Settings | None = None,
    session_factory: async_sessionmaker | None = None,
    sessions_store=None,
) -> FastAPI:
    """Wire the app; llm/registry/session_factory/sessions_store injectable for tests."""
    settings = settings or load_settings()
    if session_factory is None:
        session_factory = make_session_factory(make_engine(settings.database_url))
    app = FastAPI(title="agent")
    app.state.llm = llm or OpenAIClient(settings)
    app.state.registry = registry or default_registry(settings.workspace_root)
    app.state.session_factory = session_factory
    # RunManager 管「活着的 run」:后台 task + 事件缓冲;DB 管终局后的 run
    app.state.run_manager = RunManager(
        session_factory=session_factory,
        llm=app.state.llm,
        registry=app.state.registry,
        workspace_root=settings.workspace_root,
        model=settings.model,
        compaction_profile=settings.compaction_profile,
    )
    app.state.settings = settings
    app.state.sessions = sessions_store or RedisSessionStore.from_url(settings.redis_url)
    # chat 路由此处扫描 skills roots(<workspace_root>/.agents/skills),不重新加载 settings
    app.state.workspace_root = settings.workspace_root
    app.include_router(auth.router)
    app.include_router(agents.router)
    app.include_router(sessions.router)
    return app
