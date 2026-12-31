"""图片附件上传与预览路由:协议层 —— 鉴权、大小/格式校验、S3 503 门控与属主隔离。"""

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel

from server.api.deps import get_current_user
from server.attachments.image_ops import (
    MAX_UPLOAD_BYTES,
    ImageValidationError,
    normalize_uploaded_image,
)
from server.db import attachments as att_store
from server.db.models import User
from server.storage.base import StorageError

router = APIRouter(prefix="/api/v1/attachments", dependencies=[Depends(get_current_user)])


class ImageAttachmentOut(BaseModel):
    id: str
    attachment_id: str
    media_type: str
    width: int
    height: int
    byte_size: int
    preview_url: str


def _attachment_store(request: Request):
    store = getattr(request.app.state, "attachment_store", None)
    if store is None:
        raise HTTPException(
            status_code=503,
            detail="图片存储尚未配置（未配置 S3），请联系管理员配置后重试。",
        )
    return store


@router.post("/images", status_code=201, response_model=ImageAttachmentOut)
async def upload_image(
    request: Request,
    file: UploadFile,
    user: User = Depends(get_current_user),
) -> ImageAttachmentOut:
    store = _attachment_store(request)
    # 最多读取 10MB + 1 字节,防止超大文件撑爆内存
    raw = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(raw) > MAX_UPLOAD_BYTES:
        raise HTTPException(status_code=413, detail="单张图片不可超过 10MB")
    try:
        normalized = await asyncio.to_thread(normalize_uploaded_image, raw)
    except ImageValidationError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    try:
        aid, storage_key = await store.put_image(normalized.data, ext=normalized.ext)
    except StorageError as exc:
        raise HTTPException(status_code=503, detail=f"图片上传存储失败：{exc}") from None

    async with request.app.state.session_factory() as s:
        await att_store.create_attachment(
            s,
            id=aid,
            user_id=user.id,
            session_id=None,
            source="upload",
            storage_key=storage_key,
            media_type=normalized.media_type,
            byte_size=normalized.byte_size,
            width=normalized.width,
            height=normalized.height,
            sha256=normalized.sha256,
        )

    return ImageAttachmentOut(
        id=aid,
        attachment_id=aid,
        media_type=normalized.media_type,
        width=normalized.width,
        height=normalized.height,
        byte_size=normalized.byte_size,
        preview_url=f"/api/v1/attachments/{aid}",
    )


@router.get("/{attachment_id}")
async def get_attachment(
    attachment_id: str,
    request: Request,
    user: User = Depends(get_current_user),
) -> Response:
    # 鉴权查归属后立刻释放 DB 连接,不跨 S3 下载占池
    async with request.app.state.session_factory() as s:
        att = await att_store.get_owned_attachment(s, user.id, attachment_id)
    if att is None:
        raise HTTPException(status_code=404, detail="attachment not found")
    store = _attachment_store(request)
    try:
        data = await store.get_bytes(att.storage_key)
    except StorageError as exc:
        raise HTTPException(status_code=503, detail=f"图片读取失败：{exc}") from None
    return Response(
        content=data,
        media_type=att.media_type,
        headers={"Cache-Control": "private, max-age=31536000, immutable"},
    )
