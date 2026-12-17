"""Local 目录浏览路由:供前端目录选择弹窗逐层浏览本机文件夹。"""

from fastapi import APIRouter, Depends, HTTPException, Query

from server.api.deps import get_current_user, require_local_mode
from server.local.directories import list_directories

router = APIRouter(prefix="/api/v1/local", dependencies=[Depends(get_current_user), Depends(require_local_mode)])


@router.get("/directories")
async def get_local_directories(
    path: str | None = Query(default=None),
    show_hidden: bool = Query(default=False),
):
    try:
        return list_directories(path=path or None, show_hidden=show_hidden)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
