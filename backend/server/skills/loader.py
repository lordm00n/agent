"""Skill 解析与沙箱扫描。

运行时只认沙箱内 /workspace/.agents/skills(opensandbox-skills spec §2):
后端本地 ~/.agents/skills 不再扫描。解析纯函数(parse_skill_text/valid_name)
同时供库导入的严格校验复用;运行时扫描宽容跳过坏 skill。
"""

import re
from dataclasses import dataclass

_NAME_RE = re.compile(r"^[a-z0-9-]+$")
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
    """解析 `---` 包裹的平铺 key: value;格式不对返回 ({}, 原文)。"""
    if not text.startswith("---"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text
    fields: dict[str, str] = {}
    for line in parts[1].splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            fields[key.strip()] = value.strip()
    return fields, parts[2].lstrip("\n")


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


async def scan_workspace_catalog(workspace, skills_root: str = SKILLS_REL_ROOT) -> SkillCatalog:
    """扫描沙箱 skills 目录:含 SKILL.md 的目录即 skill,不再深入;隐藏目录跳过;同名先到先得。"""
    files = await workspace.list_files(skills_root)
    skill_files = sorted(f for f in files if f.endswith("/SKILL.md") or f == "SKILL.md")
    found: dict[str, Skill] = {}
    skill_dirs: list[str] = []
    for rel in skill_files:
        parent_dir = rel.rsplit('/', 1)[0] if '/' in rel else ''
        # 含 SKILL.md 的目录即叶:其子目录里的 SKILL.md 是资源,不是独立 skill
        if any(parent_dir == d or parent_dir.startswith(d + '/') for d in skill_dirs):
            continue
        skill_dirs.append(parent_dir)
        # rel 相对 workspace 根:.agents/skills/<...>/SKILL.md
        parts = rel.split("/")
        if any(p.startswith(".") and p not in (".agents",) for p in parts[:-1]):
            continue
        dir_name = parts[-2] if len(parts) >= 2 else ""
        try:
            text = await workspace.read_text(rel)
        except Exception:
            continue
        parsed = parse_skill_text(text, fallback_name=dir_name)
        if parsed is None or parsed.name in found:
            continue
        root = f"{workspace.root}/{rel.rsplit('/', 1)[0]}" if "/" in rel else workspace.root
        found[parsed.name] = Skill(name=parsed.name, description=parsed.description, body=parsed.body, root=root)
    return SkillCatalog(skills=list(found.values()))
