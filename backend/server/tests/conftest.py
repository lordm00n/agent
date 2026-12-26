"""共享 fixtures:内存库 session factory + 假环境变量(DATABASE_URL 的值不会被真正使用)。"""

import pytest
from fakeredis import FakeAsyncRedis
from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from server.db.base import init_db


# create_app 会加载 settings;测试没有真实 key/数据库/Redis,给假的。
# DATABASE_URL 的值不会被用到(session_factory 由下方 fixture 显式注入)。
# 同时禁用 dotenv 并清掉沙箱/对象存储变量:开发机 backend/.env 里填了真实
# OPEN_SANDBOX_*/S3_* 时,不得泄漏进测试(否则 run 会去连真实沙箱或对象存储)。
_SANDBOX_STORAGE_KEYS = (
    "ENABLE_LOCAL_MODE", "SANDBOX_HANDLE_CACHE_SIZE", "SANDBOX_HANDLE_IDLE_SECONDS",
    "OPEN_SANDBOX_DOMAIN", "OPEN_SANDBOX_API_KEY", "SANDBOX_IMAGE", "SANDBOX_HOST_ROOT",
    "SANDBOX_WORKSPACE_ROOT", "SANDBOX_IDLE_TIMEOUT_SECONDS",
    "S3_ENDPOINT_URL", "S3_REGION", "S3_ACCESS_KEY", "S3_SECRET_KEY", "S3_BUCKET", "S3_PREFIX",
    "TAVILY_API_KEY",
)


@pytest.fixture(autouse=True)
def _fake_env(monkeypatch):
    for key in ("SERVER_HOST", "SERVER_PORT", "A2A_BASE_URL", "A2A_MAX_DEPTH", "DB_POOL_PRE_PING", "DB_POOL_RECYCLE", "DB_POOL_SIZE", "DB_MAX_OVERFLOW"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-test")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite://")
    monkeypatch.setenv("JWT_SECRET", "test-secret")
    monkeypatch.setenv("REDIS_URL", "redis://localhost:6379/0")
    # 默认每个 app 独立,不访问开发机 Redis;多实例用例显式注入同一后端。
    monkeypatch.setattr("server.api.app.redis_from_url", lambda *a, **kw: FakeAsyncRedis())
    for key in _SANDBOX_STORAGE_KEYS:
        monkeypatch.delenv(key, raising=False)
    # 普通测试显式选择模拟沙箱;验证真实 SDK 和默认值的用例单独覆盖。
    monkeypatch.setenv("SANDBOX_LOCAL_SIMULATION", "true")
    monkeypatch.setattr("server.settings.load_dotenv", lambda *a, **kw: False)


# 独立临时 SQLite 库:每个 AsyncSession 持有独立连接,避免 StaticPool 单连接在并发事务下互相 rollback
@pytest.fixture
async def session_factory(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        connect_args={"timeout": 30},
    )
    await init_db(engine)

    # SQLite 会忽略 FOR UPDATE;在测试层把带行锁的查询升级为写事务,避免业务代码夹杂 SQLite 兼容分支
    def _sqlite_for_update_lock(state):
        if (
            state.session.get_bind() is engine.sync_engine
            and getattr(state.statement, "_for_update_arg", None) is not None
        ):
            conn = state.session.connection()
            if not conn.connection.driver_connection.in_transaction:
                conn.exec_driver_sql("BEGIN IMMEDIATE")

    event.listen(Session, "do_orm_execute", _sqlite_for_update_lock)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        yield factory
    finally:
        event.remove(Session, "do_orm_execute", _sqlite_for_update_lock)
        await engine.dispose()
