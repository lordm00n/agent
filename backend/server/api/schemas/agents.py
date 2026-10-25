"""Agent CRUD schemas."""

from pydantic import BaseModel, ConfigDict, Field


class AgentCreate(BaseModel):
    name: str = Field(min_length=1)
    system_prompt: str = ""


class AgentUpdate(BaseModel):
    """PATCH 语义:字段可选,只传要改的。"""

    name: str | None = Field(default=None, min_length=1)
    system_prompt: str | None = None


class AgentOut(BaseModel):
    """Agent 的对外视图;从 ORM 对象直接读取。"""

    model_config = ConfigDict(from_attributes=True)

    id: str
    name: str
    system_prompt: str
    is_default: bool
