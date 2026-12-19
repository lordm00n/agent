"""启动建表:独立 SQLite 连接验证并发,MySQL 命名锁只验证连接与调用顺序。"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from sqlalchemy import event, inspect
from sqlalchemy.ext.asyncio import create_async_engine

from server.db.base import Base, init_db


def _sqlite_serial_engine(url: str):
    """测试层给 SQLite 建表事务加 BEGIN IMMEDIATE,模拟 MySQL GET_LOCK 的串行语义。"""
    engine = create_async_engine(url, connect_args={"timeout": 30})

    @event.listens_for(engine.sync_engine, "connect")
    def _disable_implicit_begin(dbapi_conn, _):
        dbapi_conn.isolation_level = None

    @event.listens_for(engine.sync_engine, "begin")
    def _begin_immediate(conn):
        conn.exec_driver_sql("BEGIN IMMEDIATE")

    return engine


# 多实例同时冷启动同一空库,所有初始化都成功且所有表都建齐
async def test_concurrent_init_creates_all_tables(tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'cold.db'}"
    engines = [_sqlite_serial_engine(url) for _ in range(3)]
    try:
        results = await asyncio.gather(*(init_db(e) for e in engines), return_exceptions=True)
        assert results == [None] * len(engines)
        async with engines[0].connect() as conn:
            tables = await conn.run_sync(lambda c: inspect(c).get_table_names())
            assert set(tables) == set(Base.metadata.tables)
    finally:
        for engine in engines:
            await engine.dispose()


@pytest.mark.parametrize("acquired", [1, 0, None])
# MySQL 只有拿到锁才可建表,建表异常也要在原连接释放锁;超时或异常空值应阻止启动
async def test_mysql_init_lock_lifetime(acquired):
    engine = MagicMock()
    conn = engine.begin.return_value.__aenter__.return_value
    conn.dialect.name = engine.dialect.name = "mysql"
    conn.scalar = AsyncMock(side_effect=[acquired, 1])
    conn.run_sync = AsyncMock(side_effect=ValueError("create failed"))
    if acquired == 1:
        with pytest.raises(ValueError, match="create failed"):
            await init_db(engine)
        conn.run_sync.assert_awaited_once_with(Base.metadata.create_all)
    else:
        with pytest.raises(RuntimeError, match="(?i)lock"):
            await init_db(engine)
        conn.run_sync.assert_not_awaited()
    sql = [str(call.args[0]).upper() for call in conn.scalar.await_args_list]
    assert len(sql) == (2 if acquired == 1 else 1)
    assert "GET_LOCK(" in sql[0]
    if acquired == 1:
        assert "RELEASE_LOCK(" in sql[1]
