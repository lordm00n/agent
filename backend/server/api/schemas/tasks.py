"""background_tasks 接口 schema。"""

from datetime import datetime

from pydantic import BaseModel, ConfigDict


class BackgroundTaskOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    session_id: str
    origin_run_id: str
    tool_call_id: str
    tool_name: str
    args: dict
    meta: dict | None = None
    status: str
    result: str | None = None
    error: str | None = None
    wakeup_run_id: str | None = None
    notice_delivered: bool = False
    created_at: datetime
    finished_at: datetime | None = None


class SubagentDetailOut(BaseModel):
    task: BackgroundTaskOut
    events: list[dict]
    next_seq: int
    has_more: bool
