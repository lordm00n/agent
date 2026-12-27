"""sub_agent 工具定义:主会话内动态派生或按 subagent_id 追问 SubAgent,立即后台返回任务句柄。"""

from collections.abc import Collection
from dataclasses import dataclass

from server.agent.context import subagent_placeholder
from server.tools.dispatcher import ExecutionContext, Tool, current_tool_call_id

MAX_NAME_CHARS = 64
MAX_TASK_CHARS = 8000
_FALLBACK_SUBAGENT_TOOLS: tuple[str, ...] = ("read", "bash", "edit", "write", "skill", "web_fetch", "codemode")


@dataclass(frozen=True)
class SubagentLaunched:
    """专用立即后台标记:Dispatcher 识别后直接产出 backgrounded=True,绝不走 5 秒等待。"""

    payload: dict
    meta: dict


def _normalize_name_list(raw: object, field: str) -> list[str]:
    if not isinstance(raw, list):
        raise ValueError(f"{field} 必须为字符串数组")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            raise ValueError(f"{field} 中每一项必须为非空字符串")
        val = item.strip()
        if val not in seen:
            seen.add(val)
            cleaned.append(val)
    return cleaned


def make_sub_agent_tool(ctx: ExecutionContext, *, available_tools: Collection[str] | None = None) -> Tool:
    allowed_tool_names = tuple(available_tools) if available_tools is not None else _FALLBACK_SUBAGENT_TOOLS
    allowed_tool_set = set(allowed_tool_names)

    async def _run(args: dict) -> SubagentLaunched:
        extra = set(args.keys()) - {"name", "task", "subagent_id", "tools", "skills"}
        if extra:
            raise ValueError(f"sub_agent 不接受额外参数: {', '.join(sorted(extra))}")
        task_prompt = args["task"].strip()
        if not task_prompt:
            raise ValueError("task 不能为空")
        if len(task_prompt) > MAX_TASK_CHARS:
            raise ValueError(f"task 长度不能超过 {MAX_TASK_CHARS} 字符")

        raw_sub_id = args.get("subagent_id")
        subagent_id = raw_sub_id.strip() if isinstance(raw_sub_id, str) and raw_sub_id.strip() else None

        raw_name = args.get("name")
        name = raw_name.strip() if isinstance(raw_name, str) else ""
        if subagent_id is None:
            if not name:
                raise ValueError("新建 SubAgent 时 name 不能为空")
            if len(name) > MAX_NAME_CHARS:
                raise ValueError(f"name 长度不能超过 {MAX_NAME_CHARS} 字符")
        elif name and len(name) > MAX_NAME_CHARS:
            raise ValueError(f"name 长度不能超过 {MAX_NAME_CHARS} 字符")

        tools: list[str] | None = None
        if "tools" in args:
            tools = _normalize_name_list(args["tools"], "tools")
            invalid_tools = [t for t in tools if t not in allowed_tool_set]
            if invalid_tools:
                raise ValueError(
                    f"sub_agent 不支持工具: {', '.join(invalid_tools)}"
                    f"（可选: {', '.join(allowed_tool_names)}）"
                )

        skills: list[str] | None = None
        if "skills" in args:
            skills = _normalize_name_list(args["skills"], "skills")
            catalog_skills = tuple(s.name for s in ctx.catalog.skills) if ctx.catalog is not None else ()
            catalog_set = set(catalog_skills)
            invalid_skills = [s for s in skills if s not in catalog_set]
            if invalid_skills:
                hint = f"（可选: {', '.join(catalog_skills)}）" if catalog_skills else "（当前会话无可用 skill）"
                raise ValueError(f"sub_agent 指定的 skill 不存在: {', '.join(invalid_skills)}{hint}")

        if ctx.is_subagent:
            raise ValueError("子任务禁止递归派生新的 SubAgent。")
        if ctx.task_manager is None or ctx.llm is None or ctx.workspace is None:
            raise RuntimeError("SubAgent runtime unavailable")

        tool_call_id = current_tool_call_id.get() or ""
        task_id, meta = await ctx.task_manager.launch_subagent(
            session_id=ctx.session_id,
            user_id=ctx.user_id,
            agent_id=ctx.agent_id,
            origin_run_id=ctx.run_id,
            tool_call_id=tool_call_id,
            name=name or None,
            task_prompt=task_prompt,
            subagent_id=subagent_id,
            tools=tools,
            skills=skills,
            mode=ctx.mode,
            workspace=ctx.workspace,
            sandbox_handle=ctx.sandbox_handle,
            llm=ctx.llm,
            agents_md_text=ctx.agents_md_text,
            catalog=ctx.catalog,
            settings=ctx.settings,
        )
        return SubagentLaunched(
            payload=subagent_placeholder(task_id, meta.get("subagent_id") or task_id),
            meta=meta,
        )

    return Tool(
        name="sub_agent",
        description=(
            "异步派生一个 SubAgent 或按 subagent_id 继续追问已有 SubAgent（支持并行，Local 与 Sandbox 均可用），立即返回任务句柄。"
            "新建时必须提供 name 与自包含的 task（子任务看不到主会话历史）；"
            "可选传入 tools / skills 限定子任务仅使用主 Agent 已有能力中的子集（不传则新建继承全部、追问沿用该 SubAgent 上一轮约束）。"
            "若需基于此前某个 SubAgent 的上下文追问、补充或让其返工，传入上次返回的 subagent_id 与追问内容 task 即可（可省略 name，单个 SubAgent 最多追问 5 次）。"
            "子任务与你共享工作区，请尽量为并行子任务分配互不重叠的写入文件。"
            "派发后请继续处理手头的其他工作，无需轮询；结果会在下一次推理前或空闲唤醒时自动送达。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": f"新建 SubAgent 时的显示名称（如「前端开发」「回归测试」，不超过 {MAX_NAME_CHARS} 字符）；传入 subagent_id 追问时可省略",
                },
                "task": {
                    "type": "string",
                    "description": f"新建时为自包含的完整任务说明，追问时为补充或返工指令（不超过 {MAX_TASK_CHARS} 字符）",
                },
                "subagent_id": {
                    "type": "string",
                    "description": "可选：传入此前返回的 subagent_id 以复用该 SubAgent 的历史上下文继续追问（仅非运行态可追问，最多 5 次）",
                },
                "tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        f"可选：限定该 SubAgent 允许使用的工具白名单（可选: {', '.join(allowed_tool_names)}；"
                        "传 [] 禁用全部工具；省略时新建继承全部、追问复用该 SubAgent 之前的设置）"
                    ),
                },
                "skills": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        "可选：限定该 SubAgent 允许使用的 skill 名称白名单（须为当前 <skills> 中已有名称；"
                        "传 [] 禁用全部 skills；省略时新建继承全部、追问复用该 SubAgent 之前的设置）"
                    ),
                },
            },
            "required": ["task"],
        },
        fn=_run,
        execution_mode="parallel",
        backgroundable=False,  # 走专用立即登记路径,不走 5s adopt
    )
