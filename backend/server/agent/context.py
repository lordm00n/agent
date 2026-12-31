"""Chat Completions message construction helpers."""

import json
from dataclasses import dataclass


@dataclass
class ToolCall:
    id: str
    name: str
    args: dict


def system_message(content: str) -> dict:
    return {"role": "system", "content": content}


def user_message(content: str, attachments: list[dict] | None = None) -> dict:
    msg: dict = {"role": "user", "content": content}
    if attachments:
        msg["attachments"] = attachments
    return msg


def context_message(content: str) -> dict:
    return {"role": "user", "subtype": "context", "content": content}


def backgrounded_placeholder(task_id: str, tool_name: str) -> dict:
    """工具超后台阈值转后台后的标准闭合占位 payload(进 role=tool)。"""
    return {
        "status": "backgrounded",
        "task_id": task_id,
        "tool": tool_name,
        "message": (
            "Tool is still running in the background. Continue other independent work if you have any; "
            "results will be delivered automatically on your next turn or via automatic wakeup. "
            "If you must wait for this result before proceeding, end your turn now with a brief status reply "
            "and NO tool calls — do not sleep, poll, or re-run the same command."
        ),
    }


def subagent_placeholder(task_id: str, subagent_id: str | None = None) -> dict:
    """sub_agent 专用立即后台占位 payload(进 role=tool)。"""
    return {
        "status": "backgrounded",
        "tool": "sub_agent",
        "task_id": task_id,
        "subagent_id": subagent_id or task_id,
        "message": (
            "已派发；可继续其他独立工作，结果会自动回传。"
            "若必须等待结果再继续，请直接简短回复且不调用任何工具来结束本轮，切勿 sleep 或轮询。"
        ),
    }


def _task_label(t) -> str | None:
    """提取任务简短可读标识(sub_agent 取临时名,A2A 取目标 Agent 名,bash 等取首参摘要)。"""
    args = getattr(t, "args", None)
    if t.tool_name == "sub_agent" and isinstance(args, dict):
        name = args.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    meta = getattr(t, "meta", None)
    if t.tool_name == "a2a_call_agent" and isinstance(meta, dict):
        name = meta.get("target_agent_name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    if isinstance(args, dict):
        for key in ("command", "code", "task", "path", "query"):
            val = args.get(key)
            if isinstance(val, str) and val.strip():
                collapsed = " ".join(val.split())
                return f"{collapsed[:24]}…" if len(collapsed) > 24 else collapsed
    return None


def task_result_item(t) -> dict:
    """把单条终局后台任务打包为回执项(供消息入库与父 Run SSE 复用)。"""
    item: dict = {
        "task_id": t.id,
        "tool": t.tool_name,
        "tool_call_id": t.tool_call_id,
        "status": t.status,
    }
    if t.tool_name == "sub_agent":
        meta = getattr(t, "meta", None)
        item["subagent_id"] = (meta.get("subagent_id") if isinstance(meta, dict) else None) or t.id
    label = _task_label(t)
    if label:
        item["label"] = label
    if t.result is not None:
        item["result"] = t.result
    if t.error is not None:
        item["error"] = t.error
    if t.created_at is not None and t.finished_at is not None:
        item["duration_ms"] = max(0, int((t.finished_at - t.created_at).total_seconds() * 1000))
    return item


def task_result_message(tasks: list) -> dict:
    """把一条或多条终局后台任务打包为 subtype=task_result 回执消息。"""
    items = [task_result_item(t) for t in tasks]
    return {
        "role": "user",
        "subtype": "task_result",
        "content": json.dumps({"tasks": items}, ensure_ascii=False),
    }


def pack_task_result_messages(tasks: list, *, max_bytes: int = 56_000) -> list[dict]:
    """按最终 JSON UTF-8 字节预算拆包,保证不超 MySQL TEXT 上限且不静默丢项。"""
    if not tasks:
        return []
    messages: list[dict] = []
    bucket: list[dict] = []
    for t in tasks:
        item = task_result_item(t)
        candidate = bucket + [item]
        encoded = json.dumps({"tasks": candidate}, ensure_ascii=False).encode("utf-8")
        if bucket and len(encoded) > max_bytes:
            messages.append({
                "role": "user",
                "subtype": "task_result",
                "content": json.dumps({"tasks": bucket}, ensure_ascii=False),
            })
            bucket = [item]
        else:
            bucket = candidate
    if bucket:
        messages.append({
            "role": "user",
            "subtype": "task_result",
            "content": json.dumps({"tasks": bucket}, ensure_ascii=False),
        })
    return messages


def assistant_message(content: str | None, tool_calls: list[ToolCall]) -> dict:
    """Assistant message; tool call arguments are JSON-encoded for the API."""
    msg = {"role": "assistant", "content": content}
    if tool_calls:
        msg["tool_calls"] = [
            {
                "id": tc.id,
                "type": "function",
                "function": {"name": tc.name, "arguments": json.dumps(tc.args, ensure_ascii=False)},
            }
            for tc in tool_calls
        ]
    return msg


def tool_result_message(tool_call_id: str, content: str, attachments: list[dict] | None = None) -> dict:
    msg: dict = {"role": "tool", "tool_call_id": tool_call_id, "content": content}
    if attachments:
        msg["attachments"] = attachments
    return msg


def _placeholder_result(tool_call_id: str, status: str) -> dict:
    """未完成 run 缺失的工具结果占位:带显式 status,不伪装成业务数据。"""
    content = json.dumps(
        {"status": status, "error": f"run {status} before a tool result was recorded"},
        ensure_ascii=False,
    )
    return tool_result_message(tool_call_id, content)


def repair_run_messages(messages: list, status: str) -> list | None:
    """把一个 run 的已落库消息修成可发给 LLM 的协议完整序列;损坏返回 None。

    带 tool_calls 的 assistant 后面应紧跟它的全部 tool 结果:completed 缺结果
    或出现孤儿/重复 tool 结果都算损坏(整体跳过);未完成 run 的缺失结果按
    原始调用顺序逐个补状态占位(占位只活在本次组装的视图里,不落库)。
    """
    repaired: list = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        if msg.get("role") == "tool":
            return None  # 不在任何 assistant 调用批内 —— 孤儿结果
        repaired.append(msg)
        i += 1
        tool_calls = msg.get("tool_calls") if msg.get("role") == "assistant" else None
        if not tool_calls:
            continue
        call_ids = [tc.get("id") for tc in tool_calls]
        if any(not isinstance(c, str) or not c for c in call_ids) or len(set(call_ids)) != len(call_ids):
            return None
        results: dict[str, dict] = {}
        while i < len(messages) and messages[i].get("role") == "tool":
            result = messages[i]
            call_id = result.get("tool_call_id")
            if call_id not in call_ids or call_id in results:
                return None
            results[call_id] = result
            i += 1
        if status == "completed" and len(results) != len(call_ids):
            return None
        for call_id in call_ids:
            repaired.append(results.get(call_id) or _placeholder_result(call_id, status))
    return repaired
