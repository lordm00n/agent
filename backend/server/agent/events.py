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
    attachments: list[dict] | None = None


@dataclass
class ToolMetaEvent:
    id: str
    meta: dict


@dataclass
class TaskResultEvent:
    """父 Run 忙时安全点注入子任务结果后推给前端的可重放通知(非唤醒)。"""

    tasks: list[dict]
    wakeup: bool = False


@dataclass
class CompactionStartEvent:
    pass


@dataclass
class CompactionEndEvent:
    pass


@dataclass
class DoneEvent:
    pass


@dataclass
class ErrorEvent:
    message: str


@dataclass
class CancelledEvent:
    pass


AgentEvent = (
    TextDeltaEvent | ToolStartEvent | ToolEndEvent | ToolMetaEvent | TaskResultEvent
    | CompactionStartEvent | CompactionEndEvent | DoneEvent | ErrorEvent | CancelledEvent
)

_TYPE_NAMES = {
    TextDeltaEvent: "text_delta",
    ToolStartEvent: "tool_start",
    ToolEndEvent: "tool_end",
    ToolMetaEvent: "tool_meta",
    TaskResultEvent: "task_result",
    CompactionStartEvent: "compaction_start",
    CompactionEndEvent: "compaction_end",
    DoneEvent: "done",
    ErrorEvent: "error",
    CancelledEvent: "cancelled",
}
_EVENT_TYPES = {name: cls for cls, name in _TYPE_NAMES.items()}


def encode_event(event: AgentEvent) -> str:
    return json.dumps([_TYPE_NAMES[type(event)], vars(event)], ensure_ascii=False)


def decode_event(raw: str | bytes) -> AgentEvent:
    name, fields = json.loads(raw)
    return _EVENT_TYPES[name](**fields)


def to_sse(event: AgentEvent, seq: int) -> str:
    """Serialize an event with its run-local seq to one SSE `data:` line.

    done 对外瘦身:只带 status;消息已逐条落库,事件不再携带历史。
    """
    type_name = _TYPE_NAMES[type(event)]
    if isinstance(event, TextDeltaEvent):
        payload = {"type": type_name, "seq": seq, "content": event.content}
    elif isinstance(event, ToolStartEvent):
        payload = {"type": type_name, "seq": seq, "id": event.id, "name": event.name, "args": event.args}
    elif isinstance(event, ToolEndEvent):
        payload = {"type": type_name, "seq": seq, "id": event.id, "result": event.result}
        if event.attachments:
            payload["attachments"] = event.attachments
    elif isinstance(event, ToolMetaEvent):
        payload = {"type": type_name, "seq": seq, "id": event.id, "meta": event.meta}
    elif isinstance(event, TaskResultEvent):
        payload = {"type": type_name, "seq": seq, "tasks": event.tasks, "wakeup": event.wakeup}
    elif isinstance(event, DoneEvent):
        payload = {"type": type_name, "seq": seq, "status": "completed"}
    elif isinstance(event, ErrorEvent):
        payload = {"type": type_name, "seq": seq, "message": event.message}
    else:
        payload = {"type": type_name, "seq": seq}
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"
