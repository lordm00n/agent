"""Skill 解析与沙箱扫描。

运行时只认沙箱内 /workspace/.agents/skills(opensandbox-skills spec §2):
后端本地 ~/.agents/skills 不再扫描。解析纯函数(parse_skill_text/valid_name)
同时供库导入的严格校验复用;运行时扫描宽容跳过坏 skill。
"""

import asyncio
import logging
import os
import re
from dataclasses import dataclass
from itertools import batched
from pathlib import Path

import yaml

logger = logging.getLogger(__name__)
_NAME_RE = re.compile(r"^[a-z0-9-]+$")
_FRONTMATTER_RE = re.compile(r"\A---[ \t]*\r?\n(.*?)^---[ \t]*(?:\r?\n|\Z)", re.DOTALL | re.MULTILINE)
MAX_NAME_LENGTH = 64
SKILLS_REL_ROOT = ".agents/skills"
MANIFEST_NAME = ".managed-skills.json"


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    body: str  # frontmatter 之后的正文
    root: str  # 逻辑路径:/workspace/.agents/skills/<name>

    @property
    def path(self) -> str:  # SKILL.md 逻辑路径(兼容旧字段名语义)
        return f"{self.root}/SKILL.md"


@dataclass(frozen=True)
class SkillCatalog:
    skills: list[Skill]

    def by_name(self, name: str) -> Skill | None:
        return next((s for s in self.skills if s.name == name), None)


def parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """解析 `---` 包裹的 YAML frontmatter(含多行块标量 > / |);格式不对返回 ({}, 原文)。"""
    match = _FRONTMATTER_RE.match(text)
    if not match:
        return {}, text
    body = text[match.end():].lstrip("\r\n")
    try:
        data = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return {}, text
    if not isinstance(data, dict):
        return {}, body
    fields = {
        str(k).strip(): (v.strip() if isinstance(v, str) else str(v).strip())
        for k, v in data.items()
        if v is not None and not isinstance(v, (dict, list))
    }
    return fields, body


# 兼容旧私有命名(既有代码/测试可能引用)
_parse_frontmatter = parse_frontmatter


def valid_name(name: str) -> bool:
    return (
        bool(_NAME_RE.match(name))
        and len(name) <= MAX_NAME_LENGTH
        and not name.startswith("-")
        and not name.endswith("-")
        and "--" not in name
    )


_valid_name = valid_name


def parse_skill_text(text: str, fallback_name: str = "") -> Skill | None:
    """宽容解析:无 description 或 name 非法 → None(运行时跳过坏 skill)。"""
    fields, body = parse_frontmatter(text)
    description = fields.get("description", "")
    if not description:
        return None
    name = fields.get("name") or fallback_name
    if not valid_name(name):
        return None
    return Skill(name=name, description=description, body=body, root="")


def validate_skill_text(text: str, fallback_name: str = "") -> Skill:
    """严格解析(导入/发布用):任何问题抛 ValueError 并说明原因。"""
    fields, body = parse_frontmatter(text)
    description = fields.get("description", "")
    if not description:
        raise ValueError("SKILL.md is missing required frontmatter field: description")
    name = fields.get("name") or fallback_name
    if not valid_name(name):
        raise ValueError(f"invalid skill name: {name!r} (lowercase letters, digits and single hyphens, max {MAX_NAME_LENGTH} chars)")
    return Skill(name=name, description=description, body=body, root="")


async def _scan_root(workspace, root_path: str, found: dict[str, Skill]) -> None:
    """扫描单个 skills 根目录,把未见过的合法 skill 写入 found(先到先得)。"""
    root_resolved = workspace.resolve(root_path).rstrip("/")
    prefix = root_resolved + "/"
    files = await workspace.list_files(root_path)
    candidates: list[tuple[str, str]] = []
    for f in files:
        full = workspace.resolve(f)
        if not full.startswith(prefix):
            continue
        rel = full[len(prefix):]
        if rel == "SKILL.md" or rel.endswith("/SKILL.md"):
            candidates.append((rel, full))
    candidates.sort(key=lambda item: item[0])

    skill_dirs: list[str] = []
    leaves = []
    for rel, full in candidates:
        parent_dir = rel.rsplit("/", 1)[0] if "/" in rel else ""
        # 含 SKILL.md 的目录即叶:其子目录里的 SKILL.md 是资源,不是独立 skill
        if any(parent_dir == d or (d and parent_dir.startswith(d + "/")) for d in skill_dirs):
            continue
        parts = rel.split("/")
        if any(p.startswith(".") for p in parts[:-1]):
            continue
        skill_dirs.append(parent_dir)
        dir_name = parts[-2] if len(parts) >= 2 else ""
        leaves.append((full, dir_name))

    async def read(full, dir_name):
        try:
            text = await workspace.read_text(full)
        except Exception:
            logger.warning("cannot read skill %s", full, exc_info=True)
            return None
        parsed = parse_skill_text(text, fallback_name=dir_name)
        if parsed is not None:
            return Skill(parsed.name, parsed.description, parsed.body, full.rsplit("/", 1)[0])
        return None

    # 只并发读取;叶目录判定和同名取舍始终按排序后的路径,不取决于 I/O 完成顺序。
    for group in batched(leaves, 8):
        async with asyncio.TaskGroup() as tg:
            reads = [tg.create_task(read(*leaf)) for leaf in group]
        for task in reads:
            skill = task.result()
            if skill is not None:
                found.setdefault(skill.name, skill)


async def scan_workspace_catalog(workspace, skills_root: str = SKILLS_REL_ROOT) -> SkillCatalog:
    """扫描沙箱 skills 目录:含 SKILL.md 的目录即 skill,不再深入;隐藏目录跳过;同名先到先得。"""
    found: dict[str, Skill] = {}
    await _scan_root(workspace, skills_root, found)
    return SkillCatalog(skills=list(found.values()))


async def scan_local_catalog(workspace, home_dir: str | None = None) -> SkillCatalog:
    """Local 模式双根扫描:先项目 <cwd>/.agents/skills,再 ~/.agents/skills(同名项目优先)。"""
    found: dict[str, Skill] = {}
    project_skills = workspace.resolve(SKILLS_REL_ROOT)
    user_skills = os.path.normpath(os.path.join(home_dir or str(Path.home()), SKILLS_REL_ROOT))
    await _scan_root(workspace, project_skills, found)
    if os.path.realpath(user_skills) != os.path.realpath(project_skills):
        await _scan_root(workspace, user_skills, found)
    return SkillCatalog(skills=list(found.values()))
