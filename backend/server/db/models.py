"""ORM 模型。"""

import uuid
from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKeyConstraint, Index, Integer, String, Text, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from server.db.base import Base


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    username: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    password_hash: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


class ChatSession(Base):
    __tablename__ = "sessions"
    __table_args__ = (Index("idx_sessions_parent", "parent_session_id"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(36), nullable=False)
    title: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    mode: Mapped[str] = mapped_column(String(16), nullable=False, default="sandbox")
    workspace_dir: Mapped[str | None] = mapped_column(String(512), nullable=True, default=None)
    trigger: Mapped[str] = mapped_column(String(16), nullable=False, default="user")
    parent_session_id: Mapped[str | None] = mapped_column(String(36), nullable=True, default=None)
    parent_agent_id: Mapped[str | None] = mapped_column(String(36), nullable=True, default=None)
    meta: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


class Run(Base):
    __tablename__ = "runs"
    __table_args__ = (
        UniqueConstraint("session_id", "seq"),
        Index("idx_runs_status_owner", "status", "owner_instance_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(36), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    trigger: Mapped[str] = mapped_column(String(16), nullable=False, default="user")
    prompt: Mapped[str] = mapped_column(Text, nullable=False)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="running")
    owner_instance_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


class BackgroundTask(Base):
    """通用后台工具任务表(无外键,删 session 时同事务清理)。"""

    __tablename__ = "background_tasks"
    __table_args__ = (
        Index("idx_bg_tasks_session_status", "session_id", "status", "created_at"),
        Index("idx_bg_tasks_user_status", "user_id", "status"),
        Index("idx_bg_tasks_status_owner", "status", "owner_instance_id"),
        Index("idx_bg_pending_tool", "tool_name", "notice_delivered", "status", "session_id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(36), nullable=False)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(36), nullable=False)
    origin_run_id: Mapped[str] = mapped_column(String(36), nullable=False)
    tool_call_id: Mapped[str] = mapped_column(String(255), nullable=False)
    tool_name: Mapped[str] = mapped_column(String(64), nullable=False)
    args: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    meta: Mapped[dict | None] = mapped_column(JSON, nullable=True, default=None)
    status: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    owner_instance_id: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    result: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    wakeup_run_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    notice_delivered: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    finished_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


class Message(Base):
    """单条正式消息(已定稿且成功落库才有一行);seq 为会话内全局序号。"""

    __tablename__ = "messages"
    __table_args__ = (UniqueConstraint("session_id", "seq"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(36), nullable=False)
    run_id: Mapped[str] = mapped_column(String(36), nullable=False)
    seq: Mapped[int] = mapped_column(Integer, nullable=False)
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    subtype: Mapped[str | None] = mapped_column(String(32), nullable=True, default=None)
    content: Mapped[str | None] = mapped_column(Text, nullable=True)
    tool_calls: Mapped[list | None] = mapped_column(JSON, nullable=True)
    tool_call_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    attachments: Mapped[list | None] = mapped_column(JSON, nullable=True, default=None)
    usage_tokens: Mapped[int | None] = mapped_column(Integer, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


class Attachment(Base):
    """图片附件元数据与归属表(只追加,仅首轮绑定一次 session_id;二进制存 S3)。"""

    __tablename__ = "attachments"
    __table_args__ = (
        UniqueConstraint("storage_key", name="uq_attachments_storage_key"),
        Index("idx_attachments_session_created", "session_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False)
    session_id: Mapped[str | None] = mapped_column(String(36), nullable=True, default=None)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    storage_key: Mapped[str] = mapped_column(String(512), nullable=False)
    media_type: Mapped[str] = mapped_column(String(32), nullable=False)
    byte_size: Mapped[int] = mapped_column(Integer, nullable=False)
    width: Mapped[int] = mapped_column(Integer, nullable=False)
    height: Mapped[int] = mapped_column(Integer, nullable=False)
    sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


class Compaction(Base):
    """上下文压缩检查点(只追加):boundary_seq 之前的消息已由 summary 覆盖。"""

    __tablename__ = "compactions"
    __table_args__ = (UniqueConstraint("session_id", "boundary_seq"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    session_id: Mapped[str] = mapped_column(String(36), nullable=False)
    boundary_seq: Mapped[int] = mapped_column(Integer, nullable=False)
    summary: Mapped[str] = mapped_column(Text, nullable=False)
    tokens_before: Mapped[int] = mapped_column(Integer, nullable=False)
    model: Mapped[str] = mapped_column(String(255), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


class Skill(Base):
    """Skill 中央库元数据;文件本体在对象存储,已发布版本见 SkillVersion。"""

    __tablename__ = "skills"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(64), nullable=False, unique=True)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    created_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


class SkillVersion(Base):
    """已发布版本(不可变):存在即 Ready;当前发布版 = 最大 version_no。"""

    __tablename__ = "skill_versions"
    __table_args__ = (
        UniqueConstraint("skill_id", "version_no"),
        UniqueConstraint("skill_id", "content_hash"),
        UniqueConstraint("skill_id", "id"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    skill_id: Mapped[str] = mapped_column(String(36), nullable=False)
    version_no: Mapped[int] = mapped_column(Integer, nullable=False)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    artifact_key: Mapped[str] = mapped_column(String(512), nullable=False)
    manifest: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    file_count: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    size_bytes: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    published_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    published_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


class SkillDraft(Base):
    """每个 skill 至多一份草稿;编辑只改草稿,发布才生成新版本。"""

    __tablename__ = "skill_drafts"
    __table_args__ = (
        UniqueConstraint("skill_id"),
        UniqueConstraint("storage_prefix"),
        ForeignKeyConstraint(["skill_id", "base_version_id"], ["skill_versions.skill_id", "skill_versions.id"]),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    skill_id: Mapped[str] = mapped_column(String(36), nullable=False)
    base_version_id: Mapped[str | None] = mapped_column(String(36), nullable=True)
    storage_prefix: Mapped[str] = mapped_column(String(512), nullable=False)
    manifest: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    content_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    revision: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # ORM flush 时 UPDATE / DELETE 都带原 revision,未命中抛 StaleDataError。
    __mapper_args__ = {"version_id_col": revision}
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


class AgentSkill(Base):
    """Agent → Skill 版本绑定(锁定版本,发布不自动升级)。"""

    __tablename__ = "agent_skills"
    __table_args__ = (
        ForeignKeyConstraint(["skill_id", "skill_version_id"], ["skill_versions.skill_id", "skill_versions.id"]),
        UniqueConstraint("agent_id", "position"),
    )

    agent_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    skill_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    skill_version_id: Mapped[str] = mapped_column(String(36), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class SessionSkillState(Base):
    """session 已注入的受管 skills 清单镜像;沙箱内 .managed-skills.json 是真源。"""

    __tablename__ = "session_skill_states"

    session_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    manifest: Mapped[dict] = mapped_column(JSON, nullable=False, default=dict)
    manifest_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    applied_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class SandboxBinding(Base):
    """session → 沙箱句柄绑定;session_id 稳定,provider id 可变。"""

    __tablename__ = "sandbox_bindings"

    session_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(36), nullable=False, default="")
    agent_id: Mapped[str] = mapped_column(String(36), nullable=False, default="")
    provider_sandbox_id: Mapped[str | None] = mapped_column(String(255), nullable=True, unique=True)
    host_path: Mapped[str] = mapped_column(String(512), nullable=False, unique=True)
    workspace_path: Mapped[str] = mapped_column(String(255), nullable=False, default="/workspace")
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="ready")
    last_used_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())


class Agent(Base):
    __tablename__ = "agents"

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    agents_md_hash: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now(), onupdate=func.now())

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


class AgentLocalDir(Base):
    """Agent 关联的本机项目目录(无 FK,删除 Agent 时同步清理,与 agent_skills 风格一致)。"""

    __tablename__ = "agent_local_dirs"
    __table_args__ = (
        UniqueConstraint("agent_id", "path", name="uq_agent_local_dirs_agent_path"),
        Index("idx_agent_local_dirs_agent_pos", "agent_id", "position"),
    )

    id: Mapped[str] = mapped_column(String(36), primary_key=True)
    agent_id: Mapped[str] = mapped_column(String(36), nullable=False)
    path: Mapped[str] = mapped_column(String(512), nullable=False)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())

    @staticmethod
    def new_id() -> str:
        return str(uuid.uuid4())


class AgentOrchestration(Base):
    """Agent Sandbox A2A 编排目标绑定(无 FK,删除任一端 Agent 时同事务清理)。"""

    __tablename__ = "agent_orchestrations"
    __table_args__ = (
        Index("idx_agent_orch_agent_pos", "agent_id", "position"),
        Index("idx_agent_orch_target", "target_agent_id"),
    )

    agent_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    target_agent_id: Mapped[str] = mapped_column(String(36), primary_key=True)
    position: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime, server_default=func.now())
