"""sandbox_bindings / session_skill_states 存取层:唯一碰 SQL 的地方。"""

from sqlalchemy import delete, func
from sqlalchemy.ext.asyncio import AsyncSession

from server.db.models import SandboxBinding, SessionSkillState


async def get_binding(session: AsyncSession, session_id: str) -> SandboxBinding | None:
    return await session.get(SandboxBinding, session_id)


async def upsert_binding(
    session: AsyncSession, session_id: str, user_id: str, agent_id: str, provider_sandbox_id: str | None,
    host_path: str, workspace_path: str = "/workspace", status: str = "ready", *,
    commit: bool = True, new_session: bool = False,
) -> SandboxBinding:
    row = None if new_session else await get_binding(session, session_id)
    if row is None:
        row = SandboxBinding(session_id=session_id, user_id=user_id, agent_id=agent_id, provider_sandbox_id=provider_sandbox_id, host_path=host_path, workspace_path=workspace_path, status=status)
        session.add(row)
    else:
        row.user_id, row.agent_id = user_id, agent_id
        if provider_sandbox_id:
            row.provider_sandbox_id = provider_sandbox_id
        row.host_path, row.workspace_path, row.status = host_path, workspace_path, status
        row.last_used_at = func.now()
    if commit:
        await session.commit()
        await session.refresh(row)
    return row


async def get_skill_state(session: AsyncSession, session_id: str) -> SessionSkillState | None:
    return await session.get(SessionSkillState, session_id)


async def upsert_skill_state(
    session: AsyncSession, session_id: str, manifest: dict, manifest_hash: str, *,
    commit: bool = True, new_session: bool = False,
) -> SessionSkillState:
    row = None if new_session else await get_skill_state(session, session_id)
    if row is None:
        row = SessionSkillState(session_id=session_id, manifest=manifest, manifest_hash=manifest_hash)
        session.add(row)
    else:
        row.manifest, row.manifest_hash, row.applied_at = manifest, manifest_hash, func.now()
    if commit:
        await session.commit()
        await session.refresh(row)
    return row


async def delete_session_records(session: AsyncSession, session_id: str) -> None:
    """删 session 时顺带清侧表(不 commit,随调用方事务一起提交)。"""
    await session.execute(delete(SessionSkillState).where(SessionSkillState.session_id == session_id))
    await session.execute(delete(SandboxBinding).where(SandboxBinding.session_id == session_id))
