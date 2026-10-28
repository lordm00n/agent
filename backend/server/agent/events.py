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


@dataclass
class CancelledEvent:
    pass


AgentEvent = TextDeltaEvent | ToolStartEvent | ToolEndEvent | DoneEvent | ErrorEvent | CancelledEvent

_TYPE_NAMES = {
    TextDeltaEvent: "text_delta",
    ToolStartEvent: "tool_start",
    ToolEndEvent: "tool_end",
    DoneEvent: "done",
    ErrorEvent: "error",
    CancelledEvent: "cancelled",
}


def to_sse(event: AgentEvent, seq: int) -> str:
    """Serialize an event with its run-local seq to one SSE `data:` line.

    done 对外瘦身:只带 status,不外泄全量 messages(仅 Runner 落库用)。
    """
    type_name = _TYPE_NAMES[type(event)]
    if isinstance(event, TextDeltaEvent):
        payload = {"type": type_name, "seq": seq, "content": event.content}
    elif isinstance(event, ToolStartEvent):
        payload = {"type": type_name, "seq": seq, "id": event.id, "name": event.name, "args": event.args}
    elif isinstance(event, ToolEndEvent):
        payload = {"type": type_name, "seq": seq, "id": event.id, "result": event.result}
    elif isinstance(event, DoneEvent):
        payload = {"type": type_name, "seq": seq, "status": "completed"}
    elif isinstance(event, ErrorEvent):
        payload = {"type": type_name, "seq": seq, "message": event.message}
    else:
        payload = {"type": type_name, "seq": seq}
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
