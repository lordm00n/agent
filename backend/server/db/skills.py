"""skills/versions/drafts/agent_skills 存取层:唯一碰 SQL 的地方。

多数函数只 flush 不 commit,由调用方(library/路由)决定事务边界:
对象先落稳、DB 后记账,多步写要在一个事务里完成或整体回滚。
"""

from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from server.db.models import AgentSkill, Skill, SkillDraft, SkillVersion


# ---------- skills / versions ----------

async def get_skill(session: AsyncSession, skill_id: str) -> Skill | None:
    return await session.get(Skill, skill_id)


async def get_skill_by_name(session: AsyncSession, name: str) -> Skill | None:
    return await session.scalar(select(Skill).where(Skill.name == name))


async def list_skills(session: AsyncSession) -> list[Skill]:
    result = await session.execute(select(Skill).order_by(Skill.name, Skill.id))
    return list(result.scalars())


async def list_versions(session: AsyncSession, skill_id: str) -> list[SkillVersion]:
    result = await session.execute(
        select(SkillVersion).where(SkillVersion.skill_id == skill_id).order_by(SkillVersion.version_no.desc())
    )
    return list(result.scalars())


async def latest_version(session: AsyncSession, skill_id: str) -> SkillVersion | None:
    return await session.scalar(
        select(SkillVersion).where(SkillVersion.skill_id == skill_id).order_by(SkillVersion.version_no.desc()).limit(1)
    )


async def get_version(session: AsyncSession, version_id: str) -> SkillVersion | None:
    return await session.get(SkillVersion, version_id)


async def get_version_by_hash(session: AsyncSession, skill_id: str, content_hash: str) -> SkillVersion | None:
    return await session.scalar(
        select(SkillVersion).where(SkillVersion.skill_id == skill_id, SkillVersion.content_hash == content_hash)
    )


async def next_version_no(session: AsyncSession, skill_id: str) -> int:
    current = await session.scalar(select(func.max(SkillVersion.version_no)).where(SkillVersion.skill_id == skill_id))
    return (current or 0) + 1


def stage_skill(session: AsyncSession, skill: Skill) -> Skill:
    session.add(skill)
    return skill


def stage_version(session: AsyncSession, version: SkillVersion) -> SkillVersion:
    session.add(version)
    return version


# ---------- drafts ----------

async def get_draft(session: AsyncSession, skill_id: str) -> SkillDraft | None:
    return await session.scalar(select(SkillDraft).where(SkillDraft.skill_id == skill_id))


def stage_draft(session: AsyncSession, draft: SkillDraft) -> SkillDraft:
    session.add(draft)
    return draft


async def delete_draft_row(session: AsyncSession, draft: SkillDraft) -> None:
    await session.delete(draft)


# ---------- agent bindings ----------

async def list_agent_skills(session: AsyncSession, agent_id: str):
    """返回 [(AgentSkill, Skill, SkillVersion)],按 position 排序。"""
    result = await session.execute(
        select(AgentSkill, Skill, SkillVersion)
        .join(Skill, Skill.id == AgentSkill.skill_id)
        .join(SkillVersion, SkillVersion.id == AgentSkill.skill_version_id)
        .where(AgentSkill.agent_id == agent_id)
        .order_by(AgentSkill.position)
    )
    return list(result.all())


async def list_bindings_for_skill(session: AsyncSession, skill_id: str):
    """返回 [(AgentSkill, SkillVersion)],供详情页看绑定 Agents。"""
    result = await session.execute(
        select(AgentSkill, SkillVersion)
        .join(SkillVersion, SkillVersion.id == AgentSkill.skill_version_id)
        .where(AgentSkill.skill_id == skill_id)
        .order_by(AgentSkill.agent_id)
    )
    return list(result.all())


async def count_bindings_by_skill(session: AsyncSession) -> dict[str, int]:
    result = await session.execute(select(AgentSkill.skill_id, func.count()).group_by(AgentSkill.skill_id))
    return {skill_id: count for skill_id, count in result.all()}


async def validate_bindings(session: AsyncSession, bindings: list[dict]) -> list[tuple[Skill, SkillVersion]]:
    """校验绑定列表:skill/version 存在且 version 属于 skill、无重复 skill。"""
    seen: set[str] = set()
    resolved = []
    for item in bindings:
        skill_id, version_id = item["skill_id"], item["version_id"]
        if skill_id in seen:
            raise ValueError(f"duplicate skill binding: {skill_id}")
        seen.add(skill_id)
        skill = await get_skill(session, skill_id)
        if skill is None:
            raise ValueError(f"skill not found: {skill_id}")
        version = await get_version(session, version_id)
        if version is None or version.skill_id != skill_id:
            raise ValueError(f"skill version not found: {version_id}")
        resolved.append((skill, version))
    return resolved


async def replace_agent_skills(session: AsyncSession, agent_id: str, bindings: list[dict]) -> None:
    """事务内替换绑定(只 flush,调用方 commit);先校验后删插。"""
    resolved = await validate_bindings(session, bindings)
    await session.execute(delete(AgentSkill).where(AgentSkill.agent_id == agent_id))
    for position, (skill, version) in enumerate(resolved):
        session.add(AgentSkill(agent_id=agent_id, skill_id=skill.id, skill_version_id=version.id, position=position))
    await session.flush()
