"""sessions/runs 接口 schemas(spec §5)。"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

from server.api.schemas.tasks import BackgroundTaskOut

SessionMode = Literal["sandbox", "local"]


class CreateRunIn(BaseModel):
    session_id: str | None = None
    content: str
    mode: SessionMode = "sandbox"
    workspace_dir: str | None = None
    model: str | None = None

    @field_validator("content")
    @classmethod
    def _content_not_blank(cls, v: str) -> str:
        if not v.strip():
            raise ValueError("content must not be blank")
        return v

    @field_validator("model")
    @classmethod
    def _normalize_model(cls, v: str | None) -> str | None:
        if v is None:
            return None
        trimmed = v.strip()
        return trimmed or None


class SessionSummaryOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    agent_id: str
    title: str
    mode: SessionMode = "sandbox"
    workspace_dir: str | None = None
    model: str | None = None
    trigger: str = "user"
    parent_session_id: str | None = None
    parent_agent_id: str | None = None
    parent_agent_name: str | None = None
    parent_session_title: str | None = None
    parent_session_exists: bool | None = None
    created_at: datetime
    updated_at: datetime
    latest_run_status: str | None = None
    active_run_id: str | None = None
    running_task_count: int = 0


class RunOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    session_id: str
    seq: int
    trigger: str = "user"
    prompt: str
    messages: list | None = None
    status: str
    error: str | None = None
    created_at: datetime
    finished_at: datetime | None = None


class SessionDetailOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    agent_id: str
    title: str
    mode: SessionMode = "sandbox"
    workspace_dir: str | None = None
    model: str | None = None
    trigger: str = "user"
    parent_session_id: str | None = None
    parent_agent_id: str | None = None
    parent_agent_name: str | None = None
    parent_session_title: str | None = None
    parent_session_exists: bool | None = None
    created_at: datetime
    updated_at: datetime
    runs: list[RunOut] = []
    background_tasks: list[BackgroundTaskOut] = []


class CascadeCancelItem(BaseModel):
    id: str
    tool_name: str
    label: str
    status: str
    reason: str | None = None


class CascadeCancelSummary(BaseModel):
    cancelled: list[CascadeCancelItem] = []
    unstopped: list[CascadeCancelItem] = []
    already_terminal: list[CascadeCancelItem] = []


class RunStatusOut(BaseModel):
    id: str
    session_id: str
    status: str
    cascade_cancel: CascadeCancelSummary | None = None


class SubagentDetailOut(BaseModel):
    subagent_id: str
    name: str
    task: BackgroundTaskOut
    runs: list[RunOut]
    active_run_id: str | None = None
