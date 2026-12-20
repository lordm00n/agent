"""Agent CRUD schemas。"""

import hashlib
import json

from pydantic import BaseModel, ConfigDict, Field, computed_field

from server.agent.agents_md import MAX_CHARS as AGENTS_MD_MAX_CHARS
from server.api.schemas.skills import SkillBindingIn, SkillBindingOut


class OrchestrationTargetOut(BaseModel):
    agent_id: str
    name: str


class AgentCreate(BaseModel):
    name: str = Field(min_length=1)
    agents_md: str = Field(default="", max_length=AGENTS_MD_MAX_CHARS)
    skills: list[SkillBindingIn] = []
    local_dirs: list[str] = []
    orchestration_targets: list[str] = []


class AgentUpdate(BaseModel):
    """PATCH 语义:字段可选,只传要改的;skills/local_dirs/orchestration_targets 传了即整表替换。"""

    name: str | None = Field(default=None, min_length=1)
    agents_md: str | None = Field(default=None, max_length=AGENTS_MD_MAX_CHARS)
    expected_revision: str | None = None
    skills: list[SkillBindingIn] | None = None
    local_dirs: list[str] | None = None
    orchestration_targets: list[str] | None = None


class AgentOut(BaseModel):
    """Agent 的对外视图(含绑定的 skills 版本、编排目标与关联的本地项目目录)。

    agents_md 正文仅在单个 GET/创建/更新时回填;列表为 None(避免逐个下载对象存储)。
    """

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    agents_md_hash: str = ""
    agents_md: str | None = None
    is_default: bool
    skills: list[SkillBindingOut] = []
    local_dirs: list[str] = []
    orchestration_targets: list[OrchestrationTargetOut] = []

    @computed_field
    @property
    def revision(self) -> str:
        """以整张编辑表单的可写内容为版本,不受 Skill/目标 Agent 展示名称变化影响。"""
        bindings = [(s.skill_id, s.version_id) for s in self.skills]
        targets = [t.agent_id for t in self.orchestration_targets]
        data = [self.id, self.name, self.agents_md_hash, bindings, self.local_dirs, targets]
        return hashlib.sha256(json.dumps(data).encode()).hexdigest()
