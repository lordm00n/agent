"""sub_agent 工具定义:主会话内动态派生临时 SubAgent,立即后台返回任务句柄。"""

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
        extra = set(args.keys()) - {"name", "task"}
        if extra:
            raise ValueError(f"sub_agent 不接受额外参数: {', '.join(sorted(extra))}")
        name = args["name"].strip()
        task_prompt = args["task"].strip()
        if not name:
            raise ValueError("name 不能为空")
        if len(name) > MAX_NAME_CHARS:
            raise ValueError(f"name 长度不能超过 {MAX_NAME_CHARS} 字符")
        if not task_prompt:
            raise ValueError("task 不能为空")
        if len(task_prompt) > MAX_TASK_CHARS:
            raise ValueError(f"task 长度不能超过 {MAX_TASK_CHARS} 字符")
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
            name=name,
            task_prompt=task_prompt,
            mode=ctx.mode,
            workspace=ctx.workspace,
            sandbox_handle=ctx.sandbox_handle,
            llm=ctx.llm,
            agents_md_text=ctx.agents_md_text,
            catalog=ctx.catalog,
            settings=ctx.settings,
        )
        return SubagentLaunched(payload=subagent_placeholder(task_id), meta=meta)

    return Tool(
        name="sub_agent",
        description=(
            "异步派生一个临时 SubAgent 在独立上下文中执行自包含子任务（支持并行，Local 与 Sandbox 均可用），立即返回任务句柄。"
            "子任务看不到主会话历史，因此 task 必须自包含目标、必要背景、范围约束与预期输出。"
            "子任务与你共享工作区，请尽量为并行子任务分配互不重叠的写入文件。"
            "派发后请继续处理手头的其他工作，无需轮询；结果会在下一次推理前或空闲唤醒时自动送达。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": f"临时显示名称（如「前端开发」「回归测试」，不超过 {MAX_NAME_CHARS} 字符）",
                },
                "task": {
                    "type": "string",
                    "description": f"自包含的完整任务说明、边界与预期输出（不超过 {MAX_TASK_CHARS} 字符）",
                },
            },
            "required": ["name", "task"],
        },
        fn=_run,
        execution_mode="parallel",
        backgroundable=False,  # 走专用立即登记路径,不走 5s adopt
    )
