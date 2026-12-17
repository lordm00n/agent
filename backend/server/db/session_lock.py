"""会话写入的共同锁顺序:先锁 sessions 主键,再访问 runs/messages。"""

import sqlite3
from contextlib import asynccontextmanager

from sqlalchemy import select, update
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession

from server.db.models import ChatSession


class SessionGone(Exception):
    """写入前会话已删除。"""


class SessionBusy(Exception):
    """会话写入冲突,可稍后重试。"""


async def lock_session(session: AsyncSession, session_id: str) -> str | None:
    """锁到当前事务结束,返回最新的归属用户;查标量避免命中 ORM 旧对象。"""
    if session.get_bind().dialect.name == "sqlite":
        # SQLite 忽略 FOR UPDATE。空更新先取得写锁,显式保留 updated_at 以免触发 onupdate。
        return await session.scalar(
            update(ChatSession).where(ChatSession.id == session_id)
            .values(updated_at=ChatSession.updated_at).returning(ChatSession.user_id)
            .execution_options(synchronize_session=False)
        )
    return await session.scalar(
        select(ChatSession.user_id).where(ChatSession.id == session_id).with_for_update()
    )


@asynccontextmanager
async def session_write(session: AsyncSession, session_id: str):
    """已有会话的独立写事务;沿用调用方已开启的事务,不提前提交。"""
    try:
        if await lock_session(session, session_id) is None:
            raise SessionGone("Session no longer exists; start a new session.")
        yield
        await session.commit()
    except OperationalError as exc:
        await session.rollback()
        code = getattr(exc.orig, "sqlite_errorcode", None)
        if exc.orig.args[:1] in ((1205,), (1213,)) or (
            code is not None and code & 0xff in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
        ):
            raise SessionBusy("Session is busy; refresh and retry.") from exc
        raise
    except BaseException:
        await session.rollback()
        raise
