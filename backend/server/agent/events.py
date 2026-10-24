"""Agent event types and SSE serialization."""

import json
from dataclasses import dataclass


@dataclass
class TextDeltaEvent:
    content: str


@dataclass
class ToolStartEvent:
    id: str
    name: str
    args: dict


@dataclass
class ToolEndEvent:
    id: str
    result: str


@dataclass
class DoneEvent:
    messages: list


@dataclass
class ErrorEvent:
    message: str


AgentEvent = TextDeltaEvent | ToolStartEvent | ToolEndEvent | DoneEvent | ErrorEvent

_TYPE_NAMES = {
    TextDeltaEvent: "text_delta",
    ToolStartEvent: "tool_start",
    ToolEndEvent: "tool_end",
    DoneEvent: "done",
    ErrorEvent: "error",
}


def to_sse(event: AgentEvent) -> str:
    """Serialize an event to one SSE `data:` line (UTF-8, keep CJK raw)."""
    type_name = _TYPE_NAMES[type(event)]
    if isinstance(event, TextDeltaEvent):
        payload = {"type": type_name, "content": event.content}
    elif isinstance(event, ToolStartEvent):
        payload = {"type": type_name, "id": event.id, "name": event.name, "args": event.args}
    elif isinstance(event, ToolEndEvent):
        payload = {"type": type_name, "id": event.id, "result": event.result}
    elif isinstance(event, DoneEvent):
        payload = {"type": type_name, "messages": event.messages}
    else:
        payload = {"type": type_name, "message": event.message}
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
