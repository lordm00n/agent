"""background_tasks 路由:协议层 —— 仅做鉴权、状态码与 schema 转换。"""

from fastapi import APIRouter, Depends, HTTPException, Request

from server.agent.tasks import TaskNotFound
from server.api.deps import get_current_user
from server.api.schemas.tasks import BackgroundTaskOut
from server.db.models import User

router = APIRouter(prefix="/api/v1", dependencies=[Depends(get_current_user)])


@router.post("/tasks/{task_id}/cancel", response_model=BackgroundTaskOut)
async def cancel_task(
    task_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    try:
        row = await request.app.state.task_manager.cancel_task(user_id=user.id, task_id=task_id)
    except TaskNotFound:
        raise HTTPException(status_code=404, detail="background task not found") from None
    return BackgroundTaskOut.model_validate(row)
