"""a2a_call_agent 工具定义与系统提示词编排清单渲染(仅 Sandbox 模式注入)。"""

from server.a2a.client import stream_agent_task
from server.auth.jwt import issue_a2a_token
from server.tools.dispatcher import ExecutionContext, Tool, current_tool_meta_cb

A2A_BACKGROUND_TIMEOUT = 15.0


def render_orchestration_section(targets: list[dict] | tuple[dict, ...]) -> str:
    """将当前 Agent 已配置的站内编排目标清单渲染为系统提示词片段;无目标返回空串。"""
    if not targets:
        return ""
    lines = [
        "# 可编排目标 Agent（A2A）",
        "当前会话运行在 Sandbox 模式下，你可以使用 `a2a_call_agent` 工具经 A2A 协议委派任务给下列站内 Agent（可并行调用，长耗时任务会自动转后台并在完成后唤醒你）：",
    ]
    for t in targets:
        skills = t.get("skills") or []
        skill_text = "、".join(
            f"{s['name']}({s['description']})" if s.get("description") else s["name"]
            for s in skills
        )
        desc = f" | Skills: {skill_text}" if skill_text else ""
        lines.append(f"- `{t['id']}` — **{t['name']}**{desc}")
    lines.append("调用时必须传入上表中的 `target_agent_id` 与清晰完整的 `task`；如需在同一子会话追问，可传入上次返回的 `context_id`。")
    return "\n".join(lines)


def _summarize_output(output: str, status: str, error: str | None) -> str:
    if status == "failed":
        return f"失败 · {error or '目标 Agent 执行失败'}"
    if status == "canceled":
        return "已终止 · 目标 Agent 任务已取消"
    text = " ".join(output.split()).strip()
    if not text:
        return "已完成 · 目标 Agent 未返回文本输出"
    return f"已完成 · {text[:120]}{'…' if len(text) > 120 else ''}"


def make_a2a_call_agent_tool(context: ExecutionContext) -> Tool:
    targets_by_id = {t["id"]: t for t in context.orchestration_targets}
    settings = context.settings

    async def _run(args: dict) -> dict:
        target_id = args["target_agent_id"].strip()
        task_prompt = args["task"].strip()
        context_id = args.get("context_id")
        if context_id is not None:
            context_id = context_id.strip() or None

        target = targets_by_id.get(target_id)
        if target is None:
            raise ValueError(f"target_agent_id {target_id!r} 不在当前 Agent 的可编排白名单内")
        if not task_prompt:
            raise ValueError("task 不能为空")
        if settings is None:
            raise RuntimeError("A2A settings unavailable")

        next_depth = context.call_depth + 1
        if next_depth > settings.a2a_max_depth:
            raise ValueError(
                f"A2A 编排调用深度超过上限（depth={next_depth}, max={settings.a2a_max_depth}），已拒绝以防循环编排。"
            )

        target_name = target["name"]
        meta_cb = current_tool_meta_cb.get()

        async def _on_started(child_context_id: str, child_task_id: str) -> None:
            if meta_cb is not None:
                await meta_cb({
                    "target_agent_id": target_id,
                    "target_agent_name": target_name,
                    "context_id": child_context_id,
                    "task_id": child_task_id,
                })

        token = issue_a2a_token(settings.jwt_secret, context.user_id, ttl_secs=600)
        endpoint = f"{settings.resolved_a2a_base_url}/a2a/agents/{target_id}"
        res = await stream_agent_task(
            endpoint_url=endpoint,
            bearer_token=token,
            prompt=task_prompt,
            context_id=context_id,
            metadata={
                "call_depth": next_depth,
                "parent_session_id": context.session_id,
                "parent_agent_id": context.agent_id,
            },
            on_task_started=_on_started,
            httpx_client_factory=context.a2a_http_client_factory,
        )
        if res["status"] == "failed":
            raise RuntimeError(res.get("error") or "目标 Agent 执行失败")
        return {
            "status": res["status"],
            "target_agent_id": target_id,
            "target_agent_name": target_name,
            "context_id": res["context_id"],
            "task_id": res["task_id"],
            "summary": _summarize_output(res["output"], res["status"], res.get("error")),
            "output": res["output"],
        }

    return Tool(
        name="a2a_call_agent",
        description="通过标准 A2A 协议（SSE）将子任务委派给当前 Agent 已配置的站内目标 Agent 执行，可并行调用，耗时较长时自动转入后台并在完成后唤醒你。",
        parameters={
            "type": "object",
            "properties": {
                "target_agent_id": {
                    "type": "string",
                    "description": "站内目标 Agent ID（必须在系统提示词列出的可编排目标清单内）",
                },
                "task": {
                    "type": "string",
                    "description": "委派给目标 Agent 执行的完整任务说明",
                },
                "context_id": {
                    "type": "string",
                    "description": "可选：复用该目标 Agent 既有子会话的 context_id 以继续追问",
                },
            },
            "required": ["target_agent_id", "task"],
        },
        fn=_run,
        execution_mode="parallel",
        backgroundable=True,
        background_timeout=A2A_BACKGROUND_TIMEOUT,
    )
