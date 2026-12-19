"""Skills 库接口 schemas。"""

from datetime import datetime

from pydantic import BaseModel, Field


class SkillBindingIn(BaseModel):
    skill_id: str
    version_id: str


class SkillBindingOut(BaseModel):
    skill_id: str
    name: str
    description: str = ""
    version_id: str
    version_no: int
    content_hash: str = ""


class SkillVersionOut(BaseModel):
    id: str
    skill_id: str
    version_no: int
    content_hash: str
    file_count: int
    size_bytes: int
    published_at: datetime | None = None


class SkillDraftOut(BaseModel):
    id: str
    skill_id: str
    base_version_id: str | None = None
    revision: int
    content_hash: str = ""
    updated_at: datetime | None = None


class BoundAgentOut(BaseModel):
    agent_id: str
    agent_name: str = ""
    version_id: str
    version_no: int


class SkillSummaryOut(BaseModel):
    id: str
    name: str
    description: str = ""
    status: str = "active"
    latest_version: SkillVersionOut | None = None
    binding_count: int = 0
    has_draft: bool = False
    updated_at: datetime | None = None


class SkillDetailOut(SkillSummaryOut):
    versions: list[SkillVersionOut] = []
    bindings: list[BoundAgentOut] = []
    draft: SkillDraftOut | None = None


class SkillFileOut(BaseModel):
    path: str
    size: int
    sha256: str = ""
    is_text: bool = False
    content: str | None = None


class SkillFilesOut(BaseModel):
    source: str  # version | draft
    version_id: str | None = None
    draft_revision: int | None = None
    files: list[SkillFileOut] = []


class DraftFileIn(BaseModel):
    content: str
    revision: int = Field(ge=1)
    draft_id: str | None = None
