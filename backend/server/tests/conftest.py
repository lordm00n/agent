"""共享 fixtures:内存库 session factory + 假环境变量(DATABASE_URL 的值不会被真正使用)。"""

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from server.db.base import init_db


# create_app 会加载 settings;测试没有真实 key/数据库/Redis,给假的。
# DATABASE_URL 的值不会被用到(session_factory 由下方 fixture 显式注入)。
@pytest.fixture(autouse=True)
def _fake_env(monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite://")
    monkeypatch.setenv("JWT_SECRET", "test-secret")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")


# SQLite 内存库:每个测试一个全新数据库,建表后以 factory 形式交给 app
@pytest.fixture
async def session_factory():
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    await init_db(engine)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    yield factory
    await engine.dispose()
