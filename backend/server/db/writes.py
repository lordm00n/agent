"""Skills / Agent 聚合写:锁主行,事务失败时释放锁并撤销已 flush 的改动。"""

from contextlib import asynccontextmanager

from sqlalchemy import update
from sqlalchemy.ext.asyncio import AsyncSession


async def lock_parent(session: AsyncSession, model, row_id: str):
    # SQLite 忽略 FOR UPDATE;用无实际变更的 UPDATE 提前取得写锁,不触发 updated_at。
    if session.get_bind().dialect.name == "sqlite":
        await session.execute(
            update(model).where(model.id == row_id).values(updated_at=model.updated_at)
            .execution_options(synchronize_session=False)
        )
    return await session.get(model, row_id, with_for_update=True, populate_existing=True)


@asynccontextmanager
async def committing(session: AsyncSession):
    # 鉴权查询可能已开启事务,不能再 session.begin()。
    try:
        yield
        await session.commit()
    except BaseException:
        await session.rollback()
        raise
