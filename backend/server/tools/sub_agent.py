"""sub_agent 工具定义:主会话内动态派生或按 subagent_id 追问 SubAgent,立即后台返回任务句柄。"""

from dataclasses import dataclass

from server.agent.context import subagent_placeholder
from server.tools.dispatcher import ExecutionContext, Tool, current_tool_call_id

MAX_NAME_CHARS = 64
MAX_TASK_CHARS = 8000


@dataclass(frozen=True)
class SubagentLaunched:
    """专用立即后台标记:Dispatcher 识别后直接产出 backgrounded=True,绝不走 5 秒等待。"""

    payload: dict
    meta: dict


def make_sub_agent_tool(ctx: ExecutionContext) -> Tool:
    async def _run(args: dict) -> SubagentLaunched:
        extra = set(args.keys()) - {"name", "task", "subagent_id"}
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
            },
            "required": ["task"],
        },
        fn=_run,
        execution_mode="parallel",
        backgroundable=False,  # 走专用立即登记路径,不走 5s adopt
    )
