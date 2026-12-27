"""SQLAlchemy async 基础设施:Base、engine/session 工厂、启动建表。"""

from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase
from sqlalchemy.pool import StaticPool

from server.settings import DEFAULT_MYSQL_POOL_OPTIONS


class Base(DeclarativeBase):
    pass


def make_engine(database_url: str, *, pool_options: dict[str, int | bool] | None = None) -> AsyncEngine:
    """MySQL 复用有界连接池;SQLite 保留方言默认池(内存库使用 StaticPool)。"""
    is_mysql = make_url(database_url).get_backend_name() == "mysql"
    options = dict(pool_options if pool_options is not None else DEFAULT_MYSQL_POOL_OPTIONS) if is_mysql else {}
    return create_async_engine(database_url, **options)


async def ping_database(session_factory: async_sessionmaker) -> None:
    async with session_factory() as session:
        engine = session.bind
        if isinstance(engine, AsyncEngine) and engine.dialect.name == "sqlite" and isinstance(engine.pool, StaticPool):
            # 内存库共用一条连接;用方言的只读游标探活,避免 Session 归还连接时回滚别人的事务。
            ok = await session.run_sync(lambda _: engine.dialect.do_ping(engine.pool.connection.dbapi_connection))
            if not ok:
                raise ConnectionError
            return
        await session.execute(text("SELECT 1"))


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker:
    """engine → async session 工厂;expire_on_commit=False 让 commit 后仍可读 ORM 属性。"""
    return async_sessionmaker(engine, expire_on_commit=False)


async def init_db(engine: AsyncEngine) -> None:
    """串行执行检查和建表;已有表的迁移由发布流程负责。"""
    from server.db import models  # noqa: F401  确保模型注册进 Base.metadata

    async with engine.begin() as conn:
        if conn.dialect.name != "mysql":
            await conn.run_sync(Base.metadata.create_all)
            return

        # MySQL DDL 隐式提交,用同一连接持有库级命名锁,锁名不超过 64 字符。
        name = "CONCAT('agent.init.', MD5(DATABASE()))"
        try:
            if await conn.scalar(text(f"SELECT GET_LOCK({name}, 30)")) != 1:
                raise RuntimeError("Cannot acquire database init lock; check MySQL and retry startup")
            try:
                await conn.run_sync(Base.metadata.create_all)
            finally:
                if await conn.scalar(text(f"SELECT RELEASE_LOCK({name})")) != 1:
                    raise RuntimeError("Cannot release database init lock; check MySQL and retry startup")
        except BaseException:
            # 取消或网络错误时锁状态可能未知,不能将可能持锁的连接还给池。
            await conn.invalidate()
            raise
