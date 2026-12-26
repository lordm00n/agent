"""background_tasks 与 sub_agent 只读详情路由:协议层 —— 仅做鉴权、状态码与 schema 转换。"""

from fastapi import APIRouter, Depends, HTTPException, Request

from server.agent.tasks import TaskNotFound
from server.api.deps import get_current_user
from server.api.schemas.sessions import RunOut, SubagentDetailOut
from server.api.schemas.tasks import BackgroundTaskOut
from server.db import messages as msg_store
from server.db import sessions as session_store
from server.db import tasks as task_store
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


@router.get("/tasks/{task_id}/subagent", response_model=SubagentDetailOut)
async def get_subagent_detail(
    task_id: str,
    request: Request,
    user: User = Depends(get_current_user),
):
    async with request.app.state.session_factory() as s:
        task = await task_store.get_owned_task(s, user.id, task_id)
        if task is None or task.tool_name != "sub_agent":
            raise HTTPException(status_code=404, detail="subagent task not found")
        subagent_id = str((task.meta or {}).get("subagent_id") or task.id)
        sub_sess = await session_store.get_owned_session(s, user.id, subagent_id)
        if sub_sess is None or sub_sess.trigger != "subagent":
            raise HTTPException(status_code=404, detail="subagent session not found")
        latest_task = await task_store.get_latest_subagent_task(s, task.session_id, subagent_id) or task
        runs = await session_store.list_runs(s, subagent_id)
        grouped = msg_store.messages_by_run(await msg_store.list_session_messages(s, subagent_id))
    active_run_id = runs[-1].id if runs and runs[-1].status == "running" else None
    return SubagentDetailOut(
        subagent_id=subagent_id,
        name=sub_sess.title or str(latest_task.args.get("name") or "SubAgent"),
        task=BackgroundTaskOut.model_validate(latest_task),
        runs=[
            RunOut(
                id=r.id,
                session_id=r.session_id,
                seq=r.seq,
                trigger=r.trigger,
                prompt=r.prompt,
                messages=grouped.get(r.id, []),
                status=r.status,
                error=r.error,
                created_at=r.created_at,
                finished_at=r.finished_at,
            )
            for r in runs
        ],
        active_run_id=active_run_id,
    )
