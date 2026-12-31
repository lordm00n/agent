"""Built-in tools 组装:per-run 把工具绑到该 session 的 SandboxWorkspace。"""

from collections.abc import Collection
from dataclasses import replace
from pathlib import Path

from server.sandbox.workspace import LocalWorkspaceBackend, SandboxWorkspace, Workspace
from server.skills.loader import SkillCatalog

from .bash import make_bash_tool
from .codemode.tool import make_codemode_tool
from .dispatcher import ExecutionContext, ToolDispatcher
from .edit import make_edit_tool
from .file_versions import FileGuard, FileVersionTracker
from .read import make_read_tool
from .registry import ToolRegistry
from .write import make_write_tool

# skills / a2a 是独立领域包,这里只做注册
from ..a2a.tool import make_a2a_call_agent_tool
from ..skills.tool import make_skill_tool
from .sub_agent import make_sub_agent_tool
from .view_image import make_view_image_tool
from .web_extract import make_web_extract_tool
from .web_fetch import make_web_fetch_tool
from .web_search import make_web_search_tool


_SUBAGENT_BASE_TOOLS: tuple[str, ...] = (
    "read",
    "bash",
    "edit",
    "write",
    "skill",
    "web_fetch",
    "codemode",
)


def available_subagent_tool_names(settings=None) -> tuple[str, ...]:
    """返回当前环境允许 SubAgent 使用的内置工具名集合(单一事实源,不含 sub_agent / a2a_call_agent)。"""
    names = list(_SUBAGENT_BASE_TOOLS)
    if settings is not None and getattr(settings, "tavily_api_key", ""):
        idx = names.index("codemode")
        names[idx:idx] = ["web_search", "web_extract"]
    return tuple(names)


def build_registry(
    workspace: Workspace,
    catalog: SkillCatalog | None = None,
    context: ExecutionContext | None = None,
    *,
    allowed_tools: Collection[str] | None = None,
) -> ToolRegistry:
    """组装一个 run 或子实例的 registry:内置工具绑定到该执行者的 workspace 与独立文件版本基线。"""
    base_ctx = context or ExecutionContext(workspace=workspace)
    tracker = base_ctx.file_tracker if isinstance(base_ctx.file_tracker, FileVersionTracker) else FileVersionTracker()
    ctx = replace(base_ctx, workspace=workspace, file_tracker=tracker)
    lock_scope = ctx.session_id or (ctx.sandbox_handle.host_path if ctx.sandbox_handle is not None else "")
    file_guard = FileGuard(workspace, tracker, redis_client=ctx.redis_client, lock_scope=lock_scope)

    allowed = set(allowed_tools) if allowed_tools is not None else None
    dispatcher = ToolDispatcher(ctx)
    reg = ToolRegistry(dispatcher)
    if allowed is None or "read" in allowed:
        reg.register(make_read_tool(workspace, file_guard=file_guard))
    if allowed is None or "bash" in allowed:
        reg.register(make_bash_tool(workspace))
    if allowed is None or "edit" in allowed:
        reg.register(make_edit_tool(workspace, file_guard=file_guard))
    if allowed is None or "write" in allowed:
        reg.register(make_write_tool(workspace, file_guard=file_guard))
    if allowed is None or "skill" in allowed:
        reg.register(make_skill_tool(workspace, catalog or SkillCatalog(skills=[])))
    # 仅配置了 TAVILY_API_KEY 时注入 web_search 与 web_extract(Key 仅留后端,沙箱不可见)
    tavily_key = getattr(ctx.settings, "tavily_api_key", "") if ctx.settings is not None else ""
    blocked_urls = getattr(ctx.settings, "web_blocked_urls", ()) if ctx.settings is not None else ()
    has_web_extract = bool(tavily_key) and (allowed is None or "web_extract" in allowed)
    vision_model = getattr(ctx.settings, "vision_model", "") if ctx.settings is not None else ""
    has_view_image = (ctx.model_supports_image or bool(vision_model)) and (allowed is None or "view_image" in allowed)
    if allowed is None or "web_fetch" in allowed:
        reg.register(make_web_fetch_tool(
            suggest_web_extract=has_web_extract,
            suggest_view_image=has_view_image,
            blocked_urls=blocked_urls,
        ))
    if has_view_image:
        reg.register(make_view_image_tool(ctx))
    if tavily_key and (allowed is None or "web_search" in allowed):
        reg.register(make_web_search_tool(tavily_key, blocked_urls=blocked_urls))
    if has_web_extract:
        reg.register(make_web_extract_tool(tavily_key, blocked_urls=blocked_urls))
    # 仅 Sandbox 模式且非子实例且配置了非空 orchestration_targets 时注入 a2a_call_agent;Local 模式绝不注入
    if not ctx.is_subagent and ctx.mode == "sandbox" and ctx.orchestration_targets and (allowed is None or "a2a_call_agent" in allowed):
        reg.register(make_a2a_call_agent_tool(ctx))
    # Local 与 Sandbox 主 Run 及 task_wakeup 均注入 sub_agent;子实例与 a2a 禁止
    if (
        not ctx.is_subagent
        and ctx.trigger in ("user", "task_wakeup")
        and ctx.task_manager is not None
        and ctx.llm is not None
        and bool(ctx.session_id)
        and (allowed is None or "sub_agent" in allowed)
    ):
        reg.register(make_sub_agent_tool(ctx, available_tools=available_subagent_tool_names(ctx.settings)))
    # codemode 最后注册:快照含允许嵌套调用的工具(排除自身与 sub_agent,防递归与越权)
    if allowed is None or "codemode" in allowed:
        callable_tools = [t for t in dispatcher.tools.values() if t.name != "sub_agent"]
        reg.register(make_codemode_tool(workspace, dispatcher, callable_tools))
    return reg


def default_registry(cwd: str, catalog: SkillCatalog | None = None) -> ToolRegistry:
    """兼容入口:cwd 视为本地模拟沙箱的挂载目录(测试用);生产走 build_registry + 真实沙箱。"""
    workspace = SandboxWorkspace(LocalWorkspaceBackend(Path(cwd)), root="/workspace")
    return build_registry(workspace, catalog)
