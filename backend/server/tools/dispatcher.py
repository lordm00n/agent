"""ToolDispatcher:per-run 工具分发单入口(spec §3)。

LLM 直接调用经 ToolRegistry.execute()(JSON 包装)进入 dispatch();
未来的 codemode 嵌套调用走同一 dispatch() 拿结构化 ToolOutcome。
职责:查工具、参数校验、sequential 串行锁、异常收敛。业务规则仍在各 Tool.fn。
"""

import asyncio
import contextvars
import inspect
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass
from typing import Any, Literal

from server.agent.context import backgrounded_placeholder
from server.sandbox.manager import SandboxHandle
from server.telemetry import trace_tool

ExecutionMode = Literal["parallel", "sequential"]

# 每工具调用独立的运行期元数据上报回调(如 A2A 首帧拿到 contextId 后实时透传),并行调用互不串扰
current_tool_meta_cb: contextvars.ContextVar[Callable[[dict], Awaitable[None]] | None] = contextvars.ContextVar(
    "current_tool_meta_cb", default=None
)
# 当前工具调用的 tool_call_id(供 sub_agent 专用立即登记写入 BackgroundTask.tool_call_id)
current_tool_call_id: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "current_tool_call_id", default=None
)


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict
    fn: Callable[[dict], Any]
    # 默认 sequential(保守):新工具忘声明时自动走串行安全路径
    execution_mode: ExecutionMode = "sequential"
    # 仅供 codemode 生成 Python 返回类型声明,不进 LLM schemas、不做运行时校验
    output_schema: dict | None = None
    # 白名单耗时工具(bash/codemode/a2a_call_agent)开启原地转后台;默认关闭防文件并发写坏
    backgroundable: bool = False
    background_timeout: float = 15.0


@dataclass(frozen=True)
class ExecutionContext:
    user_id: str = ""
    agent_id: str = ""
    session_id: str = ""
    run_id: str = ""
    mode: str = "sandbox"
    trigger: str = "user"
    is_subagent: bool = False
    call_depth: int = 0
    workspace: object = None  # Workspace | None
    source: str = "llm"  # llm | codemode
    task_manager: object = None  # BackgroundTaskManager | None
    sandbox_handle: SandboxHandle | None = None
    on_tool_meta: Callable[[str, dict], Awaitable[None]] | None = None
    orchestration_targets: tuple[dict, ...] | list[dict] = ()
    settings: object = None
    a2a_http_client_factory: Callable | None = None
    redis_client: object = None
    file_tracker: object = None  # FileVersionTracker | None
    llm: object = None
    agents_md_text: str = ""
    catalog: object = None  # SkillCatalog | None
    session_factory: object = None
    attachment_store: object = None  # AttachmentStore | None
    model_supports_image: bool = False


@dataclass(frozen=True)
class ToolResultWithAttachments:
    """工具同时返回结构化结果与轻量图片附件引用(如 view_image)。"""

    payload: Any
    attachments: list[dict]


@dataclass
class ToolOutcome:
    ok: bool
    value: Any = None
    error: str | None = None
    backgrounded: bool = False
    meta: dict | None = None
    attachments: list[dict] | None = None


_TYPE_CHECKS = {
    "string": lambda v: isinstance(v, str),
    "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
    "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
    "boolean": lambda v: isinstance(v, bool),
    "array": lambda v: isinstance(v, list),
}


def validate_args(args: dict, schema: dict) -> str | None:
    """Check required keys and basic types; return problem text or None."""
    props = schema.get("properties", {})
    for key in schema.get("required", []):
        if key not in args:
            return f"missing required argument: {key}"
    for key, value in args.items():
        prop = props.get(key, {})
        expected = prop.get("type")
        check = _TYPE_CHECKS.get(expected)
        if check and not check(value):
            return f"argument {key} must be of type {expected}"
        if expected == "array":
            item_type = (prop.get("items") or {}).get("type")
            item_check = _TYPE_CHECKS.get(item_type)
            if item_check and not all(item_check(item) for item in value):
                return f"argument {key} items must be of type {item_type}"
    return None


class ToolDispatcher:
    def __init__(self, context: ExecutionContext | None = None):
        self._tools: dict[str, Tool] = {}
        self.context = context or ExecutionContext()
        self._sequential_lock = asyncio.Lock()

    def register(self, tool: Tool) -> None:
        self._tools[tool.name] = tool

    @property
    def tools(self) -> dict[str, Tool]:
        return self._tools

    def execution_mode(self, name: str) -> ExecutionMode | None:
        tool = self._tools.get(name)
        return tool.execution_mode if tool else None

    def schemas(self) -> list[dict]:
        return [
            {
                "type": "function",
                "function": {"name": t.name, "description": t.description, "parameters": t.parameters},
            }
            for t in self._tools.values()
        ]

    async def dispatch(
        self,
        name: str,
        args: dict,
        *,
        tool_call_id: str | None = None,
        source: str | None = None,
    ) -> ToolOutcome:
        """结构化分发:所有失败收敛为 ToolOutcome(ok=False),不抛给调用方。"""
        tool = self._tools.get(name)
        if tool is None:
            return ToolOutcome(ok=False, error=f"unknown tool: {name}")
        problem = validate_args(args, tool.parameters)
        if problem:
            return ToolOutcome(ok=False, error=problem)
        effective_source = source if source is not None else self.context.source
        should_bg = (
            tool.backgroundable
            and effective_source == "llm"
            and self.context.task_manager is not None
            and bool(self.context.session_id)
        )
        try:
            if tool.execution_mode == "sequential":
                async with self._sequential_lock:
                    return await self._invoke(tool, args, should_bg=should_bg, tool_call_id=tool_call_id, source=effective_source)
            return await self._invoke(tool, args, should_bg=should_bg, tool_call_id=tool_call_id, source=effective_source)
        except Exception as e:
            return ToolOutcome(ok=False, error=f"tool {name} failed: {e}")

    async def _invoke(
        self, tool: Tool, args: dict, *, should_bg: bool, tool_call_id: str | None, source: str = "llm",
    ) -> ToolOutcome:
        latest_meta: dict | None = None
        adopted_task_id: str | None = None
        active_trace: list = []

        async def _report_meta(meta: dict) -> None:
            nonlocal latest_meta
            latest_meta = dict(meta)
            if adopted_task_id is not None and self.context.task_manager is not None:
                await self.context.task_manager.update_meta(adopted_task_id, latest_meta)
            elif self.context.on_tool_meta is not None and tool_call_id:
                await self.context.on_tool_meta(tool_call_id, latest_meta)

        async def _run(handle: SandboxHandle | None = None):
            token = current_tool_meta_cb.set(_report_meta)
            call_token = current_tool_call_id.set(tool_call_id)
            with trace_tool(tool.name, args, tool_call_id=tool_call_id, source=source) as tt:
                active_trace.append(tt)
                try:
                    val = await _call(tool, args, handle)
                    tt.record_result(True, value=getattr(val, "payload", val))
                    return val
                except Exception as exc:
                    tt.record_result(False, error=str(exc))
                    raise
                finally:
                    current_tool_call_id.reset(call_token)
                    current_tool_meta_cb.reset(token)

        if not should_bg:
            try:
                val = await _run()
                if getattr(val, "__class__", None).__name__ == "SubagentLaunched":
                    await _report_meta(val.meta)
                    return ToolOutcome(ok=True, value=val.payload, backgrounded=True, meta=val.meta)
                if isinstance(val, ToolResultWithAttachments):
                    return ToolOutcome(ok=True, value=val.payload, meta=latest_meta, attachments=val.attachments)
                return ToolOutcome(ok=True, value=val, meta=latest_meta)
            except Exception as e:
                return ToolOutcome(ok=False, error=f"tool {tool.name} failed: {e}", meta=latest_meta)
        # 租约跟随工具协程而非 run:移交后台后,直至工具结束或取消清理完成才释放。
        coro_task = asyncio.create_task(_run(self.context.sandbox_handle))
        try:
            # 严禁用 wait_for:超时不得取消原协程,原地移交 BackgroundTaskManager
            done, _ = await asyncio.wait({coro_task}, timeout=tool.background_timeout)
        except asyncio.CancelledError:
            coro_task.cancel()
            try:
                await coro_task
            except BaseException:
                pass
            raise
        if done:
            try:
                return ToolOutcome(ok=True, value=coro_task.result(), meta=latest_meta)
            except Exception as e:
                return ToolOutcome(ok=False, error=f"tool {tool.name} failed: {e}", meta=latest_meta)
        meta_snapshot = latest_meta
        try:
            task_id = await self.context.task_manager.adopt(
                coro_task=coro_task,
                session_id=self.context.session_id,
                user_id=self.context.user_id,
                agent_id=self.context.agent_id,
                origin_run_id=self.context.run_id,
                tool_call_id=tool_call_id or "",
                tool_name=tool.name,
                args=args,
                meta=meta_snapshot,
            )
            adopted_task_id = task_id
            if active_trace:
                active_trace[0].mark_backgrounded(task_id)
            if latest_meta is not None and latest_meta != meta_snapshot:
                await self.context.task_manager.update_meta(task_id, latest_meta)
        except BaseException:
            coro_task.cancel()
            try:
                await coro_task
            except BaseException:
                pass
            raise
        return ToolOutcome(
            ok=True,
            value=backgrounded_placeholder(task_id, tool.name),
            backgrounded=True,
            meta=latest_meta,
        )


async def _call(tool: Tool, args: dict, handle: SandboxHandle | None = None):
    async with handle.lease() if handle is not None else nullcontext():
        result = tool.fn(args)
        return await result if inspect.isawaitable(result) else result
