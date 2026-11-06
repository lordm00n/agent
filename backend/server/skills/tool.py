"""skill 工具:正文取本 run catalog 快照,resource 经 workspace 读且必须落在
该 skill 目录内;skill_root 返回逻辑路径 /workspace/...(不暴露宿主机路径)。"""

import posixpath

from server.sandbox.workspace import SandboxWorkspace
from server.tools.registry import Tool

from .expand import substitute_arguments
from .loader import Skill, SkillCatalog

DEFAULT_MAX_LINES = 2000


def _resolve_resource(skill: Skill, resource: str) -> str:
    root = posixpath.normpath(skill.root)
    target = posixpath.normpath(posixpath.join(root, resource))
    if target != root and not target.startswith(root + "/"):
        raise ValueError(f"resource is outside the skill directory: {resource}")
    return target


def make_skill_tool(workspace: SandboxWorkspace, catalog: SkillCatalog, max_lines: int = DEFAULT_MAX_LINES) -> Tool:
    async def fn(args: dict) -> dict:
        skill = catalog.by_name(args["name"])
        if skill is None:
            raise ValueError(f"skill not found: {args['name']}")
        if args.get("resource"):
            path = _resolve_resource(skill, args["resource"])
            content = await workspace.read_text(path)
            lines = content.split("\n")
            if len(lines) > max_lines:
                content, truncated = "\n".join(lines[:max_lines]), True
            else:
                truncated = False
        else:
            content = substitute_arguments(skill.body, args.get("args", ""))
            truncated = False
        return {"content": content, "skill_root": skill.root, "truncated": truncated}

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
        output_schema={
            "type": "object",
            "properties": {
                "content": {"type": "string"},
                "skill_root": {"type": "string"},
                "truncated": {"type": "boolean"},
            },
            "required": ["content", "skill_root", "truncated"],
        },
        fn=fn,
        execution_mode="parallel",  # 只读 skill 文件,不写
    )
