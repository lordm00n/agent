"""skill 工具(spec §5.2):name 寻址读 SKILL.md 正文 / 目录内引用文件。

成功返回 dict,失败抛异常 —— 围栏在 registry 层(同 read/bash 等既有工具)。
执行时实时扫描 catalog(不持启动快照:registry 是 app 级单例,skill 目录可变)。
"""

from pathlib import Path

from server.tools.registry import Tool

from .expand import substitute_arguments
from .loader import Skill, default_roots, load_catalog

DEFAULT_MAX_LINES = 2000


def _load_skill(name: str, cwd: str) -> Skill:
    user_root, project_root = default_roots(cwd)
    skill = load_catalog(user_root, project_root).by_name(name)
    if skill is None:
        raise ValueError(f"skill not found: {name}")
    return skill


def _resolve_resource(skill: Skill, resource: str) -> Path:
    """resource 必须落在 skill 目录内;越界视为围栏失败。"""
    root = skill.path.parent.resolve()
    target = (root / resource).resolve()
    if root != target and root not in target.parents:
        raise ValueError(f"resource is outside the skill directory: {resource}")
    return target


def make_skill_tool(cwd: str, max_lines: int = DEFAULT_MAX_LINES) -> Tool:
    async def fn(args: dict) -> dict:
        skill = _load_skill(args["name"], cwd)
        if args.get("resource"):
            # 引用文件是静态资料,原样返回(不做模板化)
            path = _resolve_resource(skill, args["resource"])
            content = path.read_text(encoding="utf-8", errors="replace")
            if content.count("\n") + 1 > max_lines:
                lines = content.split("\n")[:max_lines]
                content, truncated = "\n".join(lines), True
            else:
                truncated = False
        else:
            content = substitute_arguments(skill.body, args.get("args", ""))
            truncated = False
        return {"content": content, "skill_root": str(skill.path.parent), "truncated": truncated}

    return Tool(
        name="skill",
        description=(
            "Load a skill's full instructions. Pass the skill name exactly as listed "
            "in the skills section; optional args replaces the skill's $ARGUMENTS "
            "placeholder; optional resource reads a file inside the skill directory."
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Skill name from the skills section"},
                "args": {"type": "string", "description": "Arguments substituted into the skill's $ARGUMENTS"},
                "resource": {"type": "string", "description": "Relative path of a file inside the skill directory"},
            },
            "required": ["name"],
        },
        fn=fn,
        execution_mode="parallel",  # 只读 skill 文件,不写
    )
