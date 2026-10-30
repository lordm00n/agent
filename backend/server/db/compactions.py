"""compactions 表存取层(store):压缩检查点只追加、取最新、boundary 单调递增。"""

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.db.models import Compaction


async def append_compaction(
    session: AsyncSession, session_id: str, boundary_seq: int, summary: str, tokens_before: int, model: str
) -> Compaction:
    """追加一条检查点并 commit;boundary 不大于现有最大值直接 ValueError。"""
    latest = await session.scalar(
        select(func.max(Compaction.boundary_seq)).where(Compaction.session_id == session_id)
    )
    if latest is not None and boundary_seq <= latest:
        raise ValueError(f"boundary_seq {boundary_seq} not greater than existing {latest}")
    row = Compaction(
        id=Compaction.new_id(), session_id=session_id, boundary_seq=boundary_seq,
        summary=summary, tokens_before=tokens_before, model=model,
    )
    session.add(row)
    await session.commit()
    await session.refresh(row)  # created_at 是服务端默认值,锚点有效性判断要读回真实值
    return row


async def latest_compaction(session: AsyncSession, session_id: str) -> Compaction | None:
    """最新检查点 = 同一 session 中 boundary_seq 最大的一行。"""
    result = await session.execute(
        select(Compaction)
        .where(Compaction.session_id == session_id)
        .order_by(Compaction.boundary_seq.desc())
        .limit(1)
    )
    return result.scalars().first()
