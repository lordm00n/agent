"""单次测试/评测独享的 SQLite，保留并发事务的独立连接。"""

from contextlib import asynccontextmanager

from sqlalchemy import event
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session

from server.db.base import init_db


@asynccontextmanager
async def temporary_db(tmp_path):
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'test.db'}",
        connect_args={"timeout": 30},
    )

    # SQLite 会忽略 FOR UPDATE;在测试层把带行锁的查询升级为写事务。
    def _sqlite_for_update_lock(state):
        if (
            state.session.get_bind() is engine.sync_engine
            and getattr(state.statement, "_for_update_arg", None) is not None
        ):
            conn = state.session.connection()
            if not conn.connection.driver_connection.in_transaction:
                conn.exec_driver_sql("BEGIN IMMEDIATE")

    event.listen(Session, "do_orm_execute", _sqlite_for_update_lock)
    try:
        await init_db(engine)
        yield async_sessionmaker(engine, expire_on_commit=False)
    finally:
        event.remove(Session, "do_orm_execute", _sqlite_for_update_lock)
        await engine.dispose()
