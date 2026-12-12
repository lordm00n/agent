"""Built-in tools 组装:per-run 把工具绑到该 session 的 SandboxWorkspace。"""

from datetime import datetime, timezone
from pathlib import Path

from server.sandbox.workspace import LocalWorkspaceBackend, SandboxWorkspace, Workspace
from server.skills.loader import SkillCatalog

from .bash import make_bash_tool
from .codemode.tool import make_codemode_tool
from .dispatcher import ExecutionContext, ToolDispatcher
from .edit import make_edit_tool
from .read import make_read_tool
from .registry import Tool, ToolRegistry
from .write import make_write_tool

# skills 是独立领域包,这里只做注册
from ..skills.tool import make_skill_tool


def _get_current_time(args: dict) -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def build_registry(workspace: Workspace, catalog: SkillCatalog | None = None, context: ExecutionContext | None = None) -> ToolRegistry:
    """组装一个 run 的 registry:get_current_time 宿主无状态,其余绑 workspace。"""
    dispatcher = ToolDispatcher(context or ExecutionContext(workspace=workspace))
    reg = ToolRegistry(dispatcher)
    reg.register(
        Tool(
            name="get_current_time",
            description="Get the current UTC time in ISO 8601 format.",
            parameters={"type": "object", "properties": {}, "required": []},
            fn=_get_current_time,
            execution_mode="parallel",
            output_schema={"type": "string"},
        )
    )
    reg.register(make_read_tool(workspace))
    reg.register(make_bash_tool(workspace))
    reg.register(make_edit_tool(workspace))
    reg.register(make_write_tool(workspace))
    reg.register(make_skill_tool(workspace, catalog or SkillCatalog(skills=[])))
    # codemode 最后注册:快照含其余全部工具(不含自身,防递归),嵌套调用走同一 dispatcher
    reg.register(make_codemode_tool(workspace, dispatcher, list(dispatcher.tools.values())))
    return reg


def default_registry(cwd: str, catalog: SkillCatalog | None = None) -> ToolRegistry:
    """兼容入口:cwd 视为本地模拟沙箱的挂载目录(测试用);生产走 build_registry + 真实沙箱。"""
    workspace = SandboxWorkspace(LocalWorkspaceBackend(Path(cwd)), root="/workspace")
    return build_registry(workspace, catalog)
