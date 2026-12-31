"""attachments 表存取层(store):元数据读写、跨会话隔离校验与原子 CAS 绑定。"""

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from server.db.models import Attachment


class AttachmentBindError(ValueError):
    """附件不存在、不属于当前用户或已被绑定到其他会话。"""


def attachment_to_ref(att: Attachment, *, label: str | None = None, filename: str | None = None) -> dict:
    """转为 messages.attachments JSON 中的轻量引用对象(绝不含二进制/base64)。"""
    ref: dict = {
        "id": att.id,
        "storage_key": att.storage_key,
        "media_type": att.media_type,
        "width": att.width,
        "height": att.height,
        "byte_size": att.byte_size,
    }
    if label:
        ref["label"] = label
    if filename:
        ref["filename"] = filename
    return ref


async def create_attachment(
    session: AsyncSession,
    *,
    id: str,
    user_id: str,
    session_id: str | None,
    source: str,
    storage_key: str,
    media_type: str,
    byte_size: int,
    width: int,
    height: int,
    sha256: str,
) -> Attachment:
    row = Attachment(
        id=id,
        user_id=user_id,
        session_id=session_id,
        source=source,
        storage_key=storage_key,
        media_type=media_type,
        byte_size=byte_size,
        width=width,
        height=height,
        sha256=sha256,
    )
    session.add(row)
    await session.commit()
    return row


async def create_attachments_batch(session: AsyncSession, rows: list[Attachment]) -> list[Attachment]:
    if not rows:
        return []
    session.add_all(rows)
    await session.commit()
    return rows


async def get_owned_attachment(session: AsyncSession, user_id: str, attachment_id: str) -> Attachment | None:
    row = await session.get(Attachment, attachment_id)
    if row is None or row.user_id != user_id:
        return None
    return row


async def get_session_attachment(
    session: AsyncSession, user_id: str, session_id: str, attachment_id: str,
) -> Attachment | None:
    """严格校验归属当前 user_id 与当前 session_id,防跨会话越权读取。"""
    row = await session.get(Attachment, attachment_id)
    if row is None or row.user_id != user_id or row.session_id != session_id:
        return None
    return row


async def check_draft_attachments(session: AsyncSession, user_id: str, attachment_ids: list[str]) -> list[Attachment]:
    """启动前快速只读预检(非最终互斥,最终绑定必须走 stage_bind_attachments 原子 CAS)。"""
    if not attachment_ids:
        return []
    if len(set(attachment_ids)) != len(attachment_ids):
        raise AttachmentBindError("附件 ID 列表包含重复项")
    result = await session.execute(
        select(Attachment).where(
            Attachment.id.in_(attachment_ids),
            Attachment.user_id == user_id,
            Attachment.session_id.is_(None),
        )
    )
    rows = {r.id: r for r in result.scalars()}
    if len(rows) != len(attachment_ids):
        raise AttachmentBindError("部分图片附件不存在、无权访问或已被使用，请重新上传后再发送。")
    return [rows[aid] for aid in attachment_ids]


async def stage_bind_attachments(
    session: AsyncSession, user_id: str, session_id: str, attachment_ids: list[str],
) -> list[dict]:
    """在已持会话写锁的事务内原子 CAS 绑定草稿附件(session_id IS NULL → session_id),返回轻量引用列表。"""
    if not attachment_ids:
        return []
    if len(set(attachment_ids)) != len(attachment_ids):
        raise AttachmentBindError("附件 ID 列表包含重复项")
    res = await session.execute(
        update(Attachment)
        .where(
            Attachment.id.in_(attachment_ids),
            Attachment.user_id == user_id,
            Attachment.session_id.is_(None),
        )
        .values(session_id=session_id)
    )
    if res.rowcount != len(attachment_ids):
        raise AttachmentBindError("部分图片附件不存在、无权访问或已被绑定到其他会话，请重新上传。")
    rows_res = await session.execute(select(Attachment).where(Attachment.id.in_(attachment_ids)))
    by_id = {r.id: r for r in rows_res.scalars()}
    return [attachment_to_ref(by_id[aid]) for aid in attachment_ids]


async def stage_delete_session_attachments(session: AsyncSession, session_ids: list[str]) -> None:
    """仅删除 DB 元数据行;S3 对象遵循只追加策略留待离线 GC,绝不在线删对象。"""
    if not session_ids:
        return
    await session.execute(delete(Attachment).where(Attachment.session_id.in_(session_ids)))
