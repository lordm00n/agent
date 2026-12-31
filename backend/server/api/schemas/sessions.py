"""sessions/runs 接口 schemas(spec §5)。"""

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from server.api.schemas.tasks import BackgroundTaskOut
from server.attachments.image_ops import MAX_ATTACHMENTS_PER_MESSAGE

SessionMode = Literal["sandbox", "local"]


class CreateRunIn(BaseModel):
    session_id: str | None = None
    content: str = ""
    attachment_ids: list[str] = Field(default_factory=list)
    mode: SessionMode = "sandbox"
    workspace_dir: str | None = None
    model: str | None = None

    @field_validator("attachment_ids")
    @classmethod
    def _validate_attachment_ids(cls, v: list[str]) -> list[str]:
        if len(v) > MAX_ATTACHMENTS_PER_MESSAGE:
            raise ValueError(f"at most {MAX_ATTACHMENTS_PER_MESSAGE} image attachments per message")
        cleaned = [item.strip() for item in v]
        if any(not item for item in cleaned):
            raise ValueError("attachment_ids must not contain blank values")
        if len(set(cleaned)) != len(cleaned):
            raise ValueError("attachment_ids must not contain duplicates")
        return cleaned

    @model_validator(mode="after")
    def _require_content_or_attachments(self) -> "CreateRunIn":
        if not self.content.strip() and not self.attachment_ids:
            raise ValueError("content or attachment_ids must not both be empty")
        return self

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
