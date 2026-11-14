"""Agent CRUD schemas。"""

from pydantic import BaseModel, ConfigDict, Field

from server.agent.agents_md import MAX_CHARS as AGENTS_MD_MAX_CHARS
from server.api.schemas.skills import SkillBindingIn, SkillBindingOut


class AgentCreate(BaseModel):
    name: str = Field(min_length=1)
    agents_md: str = Field(default="", max_length=AGENTS_MD_MAX_CHARS)
    skills: list[SkillBindingIn] = []


class AgentUpdate(BaseModel):
    """PATCH 语义:字段可选,只传要改的;skills 传了即整表替换绑定。"""

    name: str | None = Field(default=None, min_length=1)
    agents_md: str | None = Field(default=None, max_length=AGENTS_MD_MAX_CHARS)
    skills: list[SkillBindingIn] | None = None


class AgentOut(BaseModel):
    """Agent 的对外视图(含绑定的 skills 版本)。

    agents_md 正文仅在单个 GET/创建/更新时回填;列表为 None(避免逐个下载对象存储)。
    """

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    agents_md_hash: str = ""
    agents_md: str | None = None
    is_default: bool
    skills: list[SkillBindingOut] = []
