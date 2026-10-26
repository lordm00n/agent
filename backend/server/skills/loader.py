"""Skill 发现:扫描 roots → SkillCatalog。

Agent Skills spec 子集:含 SKILL.md 的目录即 skill(不再深入);无 SKILL.md 的
目录递归。frontmatter 只支持平铺 key: value,复杂 YAML 视为无该字段(spec §7:
解析器过度设计是风险)。每次调用实时扫描,不缓存 —— 会话中 skill 可变。
"""

import os
import re
from dataclasses import dataclass
from pathlib import Path

# Agent Skills spec:name 小写字母/数字/连字符,无首尾或连续连字符,≤64 字符
_NAME_RE = re.compile(r"^[a-z0-9-]+$")
MAX_NAME_LENGTH = 64


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    path: Path  # SKILL.md 绝对路径
    body: str  # frontmatter 之后的正文


@dataclass(frozen=True)
class SkillCatalog:
    skills: list[Skill]

    def by_name(self, name: str) -> Skill | None:
        return next((s for s in self.skills if s.name == name), None)


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    """解析 `---` 包裹的平铺 key: value;非字符串值返回原文(视为无该字段)。"""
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


def _valid_name(name: str) -> bool:
    return (
        bool(_NAME_RE.match(name))
        and len(name) <= MAX_NAME_LENGTH
        and not name.startswith("-")
        and not name.endswith("-")
        and "--" not in name
    )


def _load_file(path: Path) -> Skill | None:
    try:
        fields, body = _parse_frontmatter(path.read_text(encoding="utf-8"))
    except OSError:
        return None
    description = fields.get("description", "")
    if not description:
        return None  # 无 description = 无路由信息,不加载
    name = fields.get("name") or path.parent.name
    if not _valid_name(name):
        return None
    return Skill(name=name, description=description, path=path, body=body)


def _scan_dir(dir_path: Path, out: dict[str, Skill]) -> None:
    """递归扫描:SKILL.md 目录即叶;隐藏目录跳过。"""
    try:
        entries = sorted(dir_path.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith("."):
            continue
        if (entry / "SKILL.md").is_file():
            skill = _load_file(entry / "SKILL.md")
            # 先到先得:同名 skill 首次发现的获胜
            if skill and skill.name not in out:
                out[skill.name] = skill
        elif entry.is_dir():
            _scan_dir(entry, out)


def load_catalog(user_root: Path, project_root: Path) -> SkillCatalog:
    """扫描 user + project roots;user 先扫,同名先到先得。"""
    found: dict[str, Skill] = {}
    _scan_dir(Path(user_root), found)
    _scan_dir(Path(project_root), found)
    return SkillCatalog(skills=list(found.values()))


def default_roots(cwd: str) -> tuple[Path, Path]:
    """默认 roots:用户级 ~/.agents/skills + 项目级 <cwd>/.agents/skills。"""
    return Path.home() / ".agents" / "skills", Path(cwd) / ".agents" / "skills"
