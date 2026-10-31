"""Agent CRUD schemas。"""

from pydantic import BaseModel, ConfigDict, Field

from server.api.schemas.skills import SkillBindingIn, SkillBindingOut


class AgentCreate(BaseModel):
    name: str = Field(min_length=1)
    system_prompt: str = ""
    skills: list[SkillBindingIn] = []


class AgentUpdate(BaseModel):
    """PATCH 语义:字段可选,只传要改的;skills 传了即整表替换绑定。"""

    name: str | None = Field(default=None, min_length=1)
    system_prompt: str | None = None
    skills: list[SkillBindingIn] | None = None


class AgentOut(BaseModel):
    """Agent 的对外视图(含绑定的 skills 版本)。"""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    system_prompt: str
    is_default: bool
    skills: list[SkillBindingOut] = []
