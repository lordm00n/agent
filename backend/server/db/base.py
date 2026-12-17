"""SQLAlchemy async 基础设施:Base、engine/session 工厂、启动建表。"""

from sqlalchemy import inspect, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase

from server.settings import mysql_pool_options


class Base(DeclarativeBase):
    pass


def make_engine(database_url: str) -> AsyncEngine:
    """MySQL 复用有界连接池;SQLite 保留方言默认池(内存库使用 StaticPool)。"""
    options = mysql_pool_options() if make_url(database_url).get_backend_name() == "mysql" else {}
    return create_async_engine(database_url, **options)


async def ping_database(session_factory: async_sessionmaker) -> None:
    async with session_factory() as session:
        await session.execute(text("SELECT 1"))


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker:
    """engine → async session 工厂;expire_on_commit=False 让 commit 后仍可读 ORM 属性。"""
    return async_sessionmaker(engine, expire_on_commit=False)


def _ensure_runs_trigger(sync_conn) -> None:
    """存量库 runs 表缺 trigger 列时幂等补列,老数据零破坏(trigger 为 MySQL 保留字须转义)。"""
    insp = inspect(sync_conn)
    if "runs" not in insp.get_table_names():
        return
    cols = {c["name"] for c in insp.get_columns("runs")}
    if "trigger" not in cols:
        col = sync_conn.dialect.identifier_preparer.quote("trigger")
        sync_conn.execute(text(f"ALTER TABLE runs ADD COLUMN {col} VARCHAR(16) NOT NULL DEFAULT 'user'"))


async def init_db(engine: AsyncEngine) -> None:
    """创建缺失的表,存量表仅兼容补齐 runs.trigger。"""
    from server.db import models  # noqa: F401  确保模型注册进 Base.metadata

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
        await conn.run_sync(_ensure_runs_trigger)
