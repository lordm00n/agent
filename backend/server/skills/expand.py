"""显式通道:/skill:name 服务端展开(spec §5.3/§5.4)。

确定性预处理,不依赖模型自觉:识别任意位置的 /skill:name,移除命令子串,
尾部追加 <loaded_skill> 块($ARGUMENTS 已替换)。行尾截断契约:
args = 命令后同行剩余文本,换行即边界。
"""

import re

from .loader import SkillCatalog

# 命令前必须是行首或空白:避免误吃 URL 里的 /skill:
# (?:^|(?<=\s)) 用后视保持原文移除时前缀空白不被吃掉
_COMMAND_RE = re.compile(r"(?:^|(?<=\s))/skill:([a-z0-9-]+)[ \t]*([^\n]*)", re.MULTILINE)


def substitute_arguments(body: str, args: str) -> str:
    """$ARGUMENTS 四象限替换(与 skill 工具共用,spec §5.4)。"""
    if "$ARGUMENTS" in body:
        return body.replace("$ARGUMENTS", args)
    return f"{body}\n\nUser request: {args}" if args else body


def expand_skill_commands(text: str, catalog: SkillCatalog) -> str:
    """展开 text 中的全部 /skill:name 命令;无匹配原样返回。"""
    blocks: list[str] = []

    def _repl(m: re.Match) -> str:
        name, args = m.group(1), m.group(2).strip()
        skill = catalog.by_name(name)
        if skill is None:
            blocks.append(f'<skill_error name="{name}">skill not found</skill_error>')
            return m.group(0)  # 未知名字:原文保留
        content = substitute_arguments(skill.body, args)
        blocks.append(
            f'<loaded_skill name="{name}" args="{args}">\n{content}\n</loaded_skill>'
        )
        return ""

    remainder = _COMMAND_RE.sub(_repl, text).rstrip()
    if not blocks:
        return text
    return remainder + "\n\n" + "\n".join(blocks) if remainder else "\n".join(blocks)
