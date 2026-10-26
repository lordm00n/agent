"""skills 模块:发现、prompt 注入、/skill:name 展开、skill 工具。

约定见 docs/harness-kit/specs/agent-skills-2026-10-26/design.md。
"""

import json

import pytest

from server.skills.loader import load_catalog
from server.skills.prompt import render_skills_section


def _make_skill(root, name, description, body="do the thing", filename="SKILL.md"):
    """在 root 下造一个 skill 目录;filename 传普通 .md 名时造平铺文件。"""
    d = root / name
    d.mkdir(parents=True)
    content = f"---\nname: {name}\ndescription: {description}\n---\n\n{body}"
    (d / filename).write_text(content, encoding="utf-8")
    return d


def _load(user_root, project_root):
    """两个 roots 扫描,返回 name → Skill 映射。"""
    catalog = load_catalog(user_root=user_root, project_root=project_root)
    return {s.name: s for s in catalog.skills}


# ---------- loader ----------

# 含 SKILL.md 的目录即 skill,frontmatter 的 name/description 被解析出来
def test_loader_finds_skill_with_frontmatter(tmp_path):
    _make_skill(tmp_path, "github-work", "Work GitHub issues.", "rule one")
    skills = _load(tmp_path, tmp_path)
    assert "github-work" in skills
    assert skills["github-work"].description == "Work GitHub issues."
    assert skills["github-work"].body == "rule one"


# 缺 description 的 skill 不加载:没有路由信息,进了 prompt 也没法被模型选中
def test_loader_skips_skill_without_description(tmp_path):
    d = tmp_path / "no-desc"
    d.mkdir()
    (d / "SKILL.md").write_text("---\nname: no-desc\n---\nbody")
    assert _load(tmp_path, tmp_path) == {}


# name 不合法(连续连字符)不加载:防斜杠命令 / tool 参数里出现歧义名字
def test_loader_rejects_invalid_name(tmp_path):
    _make_skill(tmp_path, "bad--name", "desc")
    assert _load(tmp_path, tmp_path) == {}


# frontmatter 无 name 时回退目录名(Agent Skills spec 的可移植约定)
def test_loader_name_falls_back_to_dir(tmp_path):
    _make_skill(tmp_path, "my-skill", "desc")
    (tmp_path / "my-skill" / "SKILL.md").write_text(
        "---\ndescription: desc\n---\nbody", encoding="utf-8"
    )
    assert "my-skill" in _load(tmp_path, tmp_path)


# 无 SKILL.md 的目录要递归深入,直到找到 SKILL.md 为止(支持按类分目录存放)
def test_loader_recurses_into_plain_dirs(tmp_path):
    _make_skill(tmp_path / "coding", "deep-skill", "desc")
    assert "deep-skill" in _load(tmp_path, tmp_path)


# 含 SKILL.md 的目录不再深入:子目录里的 SKILL.md 属于外层 skill 的资源,不是独立 skill
def test_loader_does_not_recurse_into_skill_dir(tmp_path):
    d = _make_skill(tmp_path, "outer", "desc")
    _make_skill(d, "inner", "desc")
    skills = _load(tmp_path, tmp_path)
    assert "outer" in skills
    assert "inner" not in skills


# 同名 skill:后扫描的 project root 不覆盖先扫描的 user root(先到先得)
def test_loader_first_name_wins(tmp_path):
    user = tmp_path / "user"
    proj = tmp_path / "proj"
    user.mkdir(); proj.mkdir()
    _make_skill(user, "dup", "from user")
    _make_skill(proj, "dup", "from project")
    skills = _load(user, proj)
    assert len(skills) == 1
    assert skills["dup"].description == "from user"


# roots 不存在时返回空目录,不报错(全新机器上两个目录都没有是常态)
def test_loader_missing_roots_return_empty(tmp_path):
    assert load_catalog(
        user_root=tmp_path / "nope", project_root=tmp_path / "nope2"
    ).skills == []


# ---------- prompt ----------

# <skills> 段只含 name + description 元数据:正文按需加载(progressive disclosure)
def test_prompt_section_has_metadata_only(tmp_path):
    _make_skill(tmp_path, "github-work", "Work GitHub issues.", "SECRET BODY")
    catalog = load_catalog(user_root=tmp_path, project_root=tmp_path)
    section = render_skills_section(catalog)
    assert "github-work" in section
    assert "Work GitHub issues." in section
    assert "SECRET BODY" not in section
    assert "<skills>" in section and "</skills>" in section


# 无 skills 时零注入:不产生空段污染 prompt
def test_prompt_empty_catalog_renders_nothing(tmp_path):
    catalog = load_catalog(user_root=tmp_path, project_root=tmp_path)
    assert render_skills_section(catalog) == ""


# ---------- expand: $ARGUMENTS 替换 ----------

from server.skills.expand import substitute_arguments

# 四象限①:有占位符 + 有 args → 全部替换
def test_substitute_placeholder_with_args():
    assert substitute_arguments("handle $ARGUMENTS now", "issue #1") == "handle issue #1 now"


# 四象限②:有占位符 + 无 args → 替换为空串(模板仍然成立)
def test_substitute_placeholder_no_args():
    assert substitute_arguments("handle $ARGUMENTS", "") == "handle "


# 四象限③:无占位符 + 有 args → 尾部附加 User request(信息不丢)
def test_substitute_no_placeholder_appends_args():
    assert substitute_arguments("do work", "issue #1") == "do work\n\nUser request: issue #1"


# 四象限④:无占位符 + 无 args → 原样返回
def test_substitute_noop():
    assert substitute_arguments("do work", "") == "do work"


# ---------- expand: /skill:name 识别与展开 ----------

from server.skills.expand import expand_skill_commands


def _catalog_with(tmp_path, name="demo", body="step for $ARGUMENTS"):
    _make_skill(tmp_path, name, "demo skill", body)
    return load_catalog(user_root=tmp_path, project_root=tmp_path)


# 命令在消息开头:命令子串移除,args 替换 $ARGUMENTS,块追加尾部
def test_expand_command_at_start(tmp_path):
    catalog = _catalog_with(tmp_path)
    out = expand_skill_commands("/skill:demo fix the bug", catalog)
    assert "/skill:demo" not in out
    assert out.startswith('<loaded_skill name="demo" args="fix the bug">')
    assert "step for fix the bug" in out
    assert out.rstrip().endswith("</loaded_skill>")


# 命令在句中:同行剩余文本整体进 args,前半句散文保留(行尾截断契约)
def test_expand_command_mid_sentence(tmp_path):
    catalog = _catalog_with(tmp_path)
    out = expand_skill_commands("帮我 /skill:demo fix it\n然后收尾", catalog)
    assert "帮我" in out
    assert "然后收尾" in out
    assert 'args="fix it"' in out


# 换行是 args 边界:命令后另起一行的散文不被吞
def test_expand_command_args_stop_at_newline(tmp_path):
    catalog = _catalog_with(tmp_path)
    out = expand_skill_commands("/skill:demo arg1\nnext line", catalog)
    assert 'args="arg1"' in out
    assert "next line" in out


# 无 args 的裸命令:args 为空串,占位符替换为空
def test_expand_bare_command(tmp_path):
    catalog = _catalog_with(tmp_path)
    out = expand_skill_commands("/skill:demo", catalog)
    assert 'args=""' in out
    assert "step for " in out


# 不同行两个命令:两个块按出现顺序追加
def test_expand_multiple_commands_on_separate_lines(tmp_path):
    _make_skill(tmp_path, "one", "d1", "body one")
    _make_skill(tmp_path, "two", "d2", "body two")
    catalog = load_catalog(user_root=tmp_path, project_root=tmp_path)
    out = expand_skill_commands("/skill:one a\n/skill:two b", catalog)
    assert out.index('<loaded_skill name="one"') < out.index('<loaded_skill name="two"')
    assert "body one" in out and "body two" in out


# 未知名字:原文不动,尾部追加 skill_error 块(确定性反馈,模型据此澄清)
def test_expand_unknown_name_leaves_text(tmp_path):
    catalog = _catalog_with(tmp_path)
    out = expand_skill_commands("use /skill:ghost now", catalog)
    assert "use /skill:ghost now" in out
    assert '<skill_error name="ghost">' in out


# URL 里的 /skill: 不触发展开(要求行首或空白前缀)
def test_expand_ignores_url_path(tmp_path):
    catalog = _catalog_with(tmp_path)
    out = expand_skill_commands("see https://x.com/skill:demo", catalog)
    assert "https://x.com/skill:demo" in out
    assert "loaded_skill" not in out


# 无命令:原样返回
def test_expand_no_command_noop(tmp_path):
    catalog = _catalog_with(tmp_path)
    assert expand_skill_commands("普通消息", catalog) == "普通消息"


# 幂等:纯文本块(无命令)再次经过 expand 不变,历史消息可安全重入
def test_expand_idempotent_on_expanded_text(tmp_path):
    catalog = _catalog_with(tmp_path)
    once = expand_skill_commands("/skill:demo fix", catalog)
    assert expand_skill_commands(once, catalog) == once


# ---------- skill 工具 ----------

from server.skills.tool import make_skill_tool


def _tool(cwd):
    return make_skill_tool(cwd)


def _skill_root(tmp_path):
    """tool 经 default_roots 找 <cwd>/.agents/skills,skill 要造在这里。"""
    root = tmp_path / ".agents" / "skills"
    root.mkdir(parents=True, exist_ok=True)
    return root


# 工具读 SKILL.md:$ARGUMENTS 按 args 替换(与 expand 同一契约的另一入口)
async def test_tool_reads_body_with_args(tmp_path):
    _make_skill(_skill_root(tmp_path), "demo", "demo skill", "step for $ARGUMENTS")
    result = await _tool(str(tmp_path)).fn({"name": "demo", "args": "issue #1"})
    assert result["content"] == "step for issue #1"
    assert result["skill_root"] == str(tmp_path / ".agents" / "skills" / "demo")


# 工具无占位符传 args:尾部附加 User request(四象限③在 tool 入口)
async def test_tool_appends_args_without_placeholder(tmp_path):
    _make_skill(_skill_root(tmp_path), "demo", "demo skill", "plain body")
    result = await _tool(str(tmp_path)).fn({"name": "demo", "args": "x"})
    assert result["content"] == "plain body\n\nUser request: x"


# resource 读 skill 目录内引用文件,原样返回(不做模板化)
async def test_tool_reads_resource(tmp_path):
    root = _skill_root(tmp_path)
    _make_skill(root, "demo", "demo skill", "see refs")
    (root / "demo" / "refs.txt").write_text("reference text", encoding="utf-8")
    result = await _tool(str(tmp_path)).fn({"name": "demo", "resource": "refs.txt"})
    assert result["content"] == "reference text"


# resource 越界:../ 逃出 skill 目录 → 抛异常(registry 围栏兜底为 error JSON)
async def test_tool_rejects_resource_escape(tmp_path):
    root = _skill_root(tmp_path)
    _make_skill(root, "demo", "demo skill")
    (root / "secret.txt").write_text("secret", encoding="utf-8")
    with pytest.raises(ValueError, match="outside"):
        await _tool(str(tmp_path)).fn({"name": "demo", "resource": "../secret.txt"})


# resource 超 max_lines:截断并置 truncated=true(模型看到标志后可分段续读)
async def test_tool_truncates_long_resource(tmp_path):
    root = _skill_root(tmp_path)
    _make_skill(root, "demo", "demo skill")
    (root / "demo" / "long.txt").write_text("\n".join(f"line{i}" for i in range(3000)), encoding="utf-8")
    result = await _tool(str(tmp_path)).fn({"name": "demo", "resource": "long.txt"})
    assert result["truncated"] is True
    assert result["content"].endswith("line1999")


# 未知 name → 抛异常;经 registry 后降级为 error JSON(围栏契约)
async def test_tool_unknown_name_raises(tmp_path):
    _skill_root(tmp_path)
    with pytest.raises(ValueError, match="not found"):
        await _tool(str(tmp_path)).fn({"name": "ghost"})


# 注册集成:default_registry 含 skill 工具,失败路径走 error JSON 不炸循环
async def test_skill_tool_registered_and_fenced(tmp_path):
    from server.tools.builtin import default_registry

    reg = default_registry(str(tmp_path))
    assert "skill" in {t.name for t in reg._tools.values()}
    result = json.loads(await reg.execute("skill", {"name": "ghost"}))
    assert "error" in result
