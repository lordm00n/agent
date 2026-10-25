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


def user_message(content: str) -> dict:
    return {"role": "user", "content": content}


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


def tool_result_message(tool_call_id: str, content: str) -> dict:
    return {"role": "tool", "tool_call_id": tool_call_id, "content": content}
