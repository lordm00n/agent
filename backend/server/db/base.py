"""SQLAlchemy async 基础设施:Base、engine/session 工厂、启动建表。"""

from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    pass


def make_engine(database_url: str) -> AsyncEngine:
    """从连接串建 async engine。"""
    return create_async_engine(database_url)


def make_session_factory(engine: AsyncEngine) -> async_sessionmaker:
    """engine → async session 工厂;expire_on_commit=False 让 commit 后仍可读 ORM 属性。"""
    return async_sessionmaker(engine, expire_on_commit=False)


async def init_db(engine: AsyncEngine) -> None:
    """建表:表不存在才 CREATE,存在则跳过(不迁移,见 spec 风险点)。"""
    from server.db import models  # noqa: F401  确保模型注册进 Base.metadata

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
