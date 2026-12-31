"""skills/versions/drafts/agent_skills 存取层:唯一碰 SQL 的地方。

多数函数只 flush 不 commit,由调用方(library/路由)决定事务边界:
对象先落稳、DB 后记账,多步写要在一个事务里完成或整体回滚。
"""

from sqlalchemy import delete, func, select
from sqlalchemy.dialects.mysql import insert as mysql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from server.db.agents import lock_agent
from server.db.models import AgentSkill, Skill, SkillDraft, SkillVersion
from server.db.writes import lock_parent


# ---------- skills / versions ----------

async def get_skill(session: AsyncSession, skill_id: str) -> Skill | None:
    return await session.get(Skill, skill_id)


async def lock_skill(session: AsyncSession, skill_id: str) -> Skill | None:
    return await lock_parent(session, Skill, skill_id)


async def get_skill_by_name(session: AsyncSession, name: str) -> Skill | None:
    return await session.scalar(
        select(Skill).where(Skill.name == name).with_for_update().execution_options(populate_existing=True)
    )


async def lock_import_skill(session: AsyncSession, name: str, user_id: str | None) -> tuple[Skill, bool]:
    """按唯一名称抢占主行,避免 MySQL 同时锁不存在的名字再插入导致间隙锁死锁。"""
    values = dict(id=Skill.new_id(), name=name, created_by=user_id)
    if session.get_bind().dialect.name == "sqlite":
        stmt = sqlite_insert(Skill).values(**values).on_conflict_do_nothing(index_elements=["name"])
    else:
        stmt = mysql_insert(Skill).values(**values).on_duplicate_key_update(id=Skill.id)
    await session.execute(stmt)
    skill = await get_skill_by_name(session, name)
    return skill, skill.id == values["id"]


async def list_skills(session: AsyncSession) -> list[Skill]:
    result = await session.execute(select(Skill).order_by(Skill.name, Skill.id))
    return list(result.scalars())


async def list_versions(session: AsyncSession, skill_id: str) -> list[SkillVersion]:
    result = await session.execute(
        select(SkillVersion).where(SkillVersion.skill_id == skill_id).order_by(SkillVersion.version_no.desc())
    )
    return list(result.scalars())


async def latest_version(session: AsyncSession, skill_id: str, *, lock=False) -> SkillVersion | None:
    stmt = select(SkillVersion).where(SkillVersion.skill_id == skill_id).order_by(SkillVersion.version_no.desc()).limit(1)
    return await session.scalar(stmt.with_for_update() if lock else stmt)


async def get_version(session: AsyncSession, version_id: str) -> SkillVersion | None:
    return await session.get(SkillVersion, version_id)


async def get_version_by_hash(session: AsyncSession, skill_id: str, content_hash: str) -> SkillVersion | None:
    return await session.scalar(
        select(SkillVersion).where(SkillVersion.skill_id == skill_id, SkillVersion.content_hash == content_hash)
        .with_for_update()
    )


def stage_version(session: AsyncSession, version: SkillVersion) -> SkillVersion:
    session.add(version)
    return version


# ---------- drafts ----------

async def get_draft(session: AsyncSession, skill_id: str, *, lock=False) -> SkillDraft | None:
    stmt = select(SkillDraft).where(SkillDraft.skill_id == skill_id).execution_options(populate_existing=True)
    return await session.scalar(stmt.with_for_update() if lock else stmt)


def stage_draft(session: AsyncSession, draft: SkillDraft) -> SkillDraft:
    session.add(draft)
    return draft


async def delete_draft_row(session: AsyncSession, draft: SkillDraft) -> None:
    await session.delete(draft)


# ---------- agent bindings ----------

async def list_agent_skills(session: AsyncSession, agent_id: str, *, current=False):
    """返回 [(AgentSkill, Skill, SkillVersion)],按 position 排序。"""
    stmt = (
        select(AgentSkill, Skill, SkillVersion)
        .join(Skill, Skill.id == AgentSkill.skill_id)
        .join(SkillVersion, SkillVersion.id == AgentSkill.skill_version_id)
        .where(AgentSkill.agent_id == agent_id)
        .order_by(AgentSkill.position)
    )
    if current:
        stmt = stmt.with_for_update(read=True).execution_options(populate_existing=True)
    result = await session.execute(stmt)
    return list(result.all())


async def skill_summaries(session: AsyncSession, agent_ids: list[str]) -> dict[str, list[dict]]:
    """批量读取编排目标的提示词字段,不加载每个版本的文件清单。"""
    by_agent = {aid: [] for aid in agent_ids}
    if agent_ids:
        rows = await session.execute(
            select(AgentSkill.agent_id, Skill.name, Skill.description)
            .join(Skill, Skill.id == AgentSkill.skill_id)
            .where(AgentSkill.agent_id.in_(agent_ids))
            .order_by(AgentSkill.agent_id, AgentSkill.position)
        )
        for aid, name, description in rows:
            by_agent[aid].append({"name": name, "description": description})
    return by_agent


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
    if await lock_agent(session, agent_id) is None:
        raise ValueError("agent not found")
    await session.execute(delete(AgentSkill).where(AgentSkill.agent_id == agent_id))
    for position, (skill, version) in enumerate(resolved):
        session.add(AgentSkill(agent_id=agent_id, skill_id=skill.id, skill_version_id=version.id, position=position))
    await session.flush()
