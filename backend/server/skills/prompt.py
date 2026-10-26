"""skills 段渲染:把 catalog 渲染进 system prompt 的 <skills> 元数据段。

只放 name + description(progressive disclosure);正文由模型按需经 skill 工具加载。
"""

from .loader import SkillCatalog

_SKILLS_INTRO = (
    "The following skills provide specialized instructions for specific tasks.\n"
    "When the task matches a skill's description, use the skill tool to load its full content."
)


def render_skills_section(catalog: SkillCatalog) -> str:
    """渲染 <skills> 段;无 skills 返回空串(零注入)。"""
    if not catalog.skills:
        return ""
    lines = ["<skills>", _SKILLS_INTRO]
    for s in catalog.skills:
        lines.append(f"- {s.name}: {s.description}")
    lines.append("</skills>")
    return "\n".join(lines)
