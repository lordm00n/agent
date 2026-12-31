"""OpenTelemetry / Opik 观测与运行时评测单一收口模块。

业务包只调用本模块暴露的轻量上下文管理器与辅助函数,不直接 import opentelemetry
或硬编码 gen_ai.*/opik.* 属性名;未启用时全部退化为零开销 no-op。
"""

import contextvars
import json
import logging
import time
from collections.abc import AsyncIterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Link, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

from server.settings import TelemetryConfig

logger = logging.getLogger(__name__)

# 四大领域包 InstrumentationScope(映射到 Opik 的 otel.scope.name)
SCOPE_RUNTIME = "agent.runtime"
SCOPE_LLM = "agent.llm"
SCOPE_TOOLS = "agent.tools"
SCOPE_A2A = "agent.a2a"

_PROPAGATOR = TraceContextTextMapPropagator()
_current_run_trace: contextvars.ContextVar["RunTrace | None"] = contextvars.ContextVar(
    "current_run_trace", default=None
)


@dataclass
class TelemetryHandle:
    config: TelemetryConfig
    provider: TracerProvider | None = None
    owns_provider: bool = False


_active: TelemetryHandle | None = None


def build_otlp_headers(cfg: TelemetryConfig) -> dict[str, str]:
    """构造 Opik OTLP/HTTP 请求头;Authorization 必须为裸 API Key(不含 Bearer 前缀)。"""
    headers: dict[str, str] = {"projectName": cfg.project_name}
    if cfg.api_key:
        headers["Authorization"] = cfg.api_key
    if cfg.workspace:
        headers["Comet-Workspace"] = cfg.workspace
    return headers


def build_resource(cfg: TelemetryConfig, *, instance_id: str = "") -> Resource:
    """构造进程级 Resource;opik.project_name 设在 Resource 以防长 Run 分批导出断链。"""
    attrs: dict[str, str] = {
        "service.namespace": cfg.service_namespace,
        "service.name": cfg.service_name,
        "deployment.environment.name": cfg.environment,
        "opik.project_name": cfg.project_name,
    }
    if cfg.service_version:
        attrs["service.version"] = cfg.service_version
    if instance_id:
        attrs["service.instance.id"] = instance_id
    return Resource.create(attrs)


def configure_telemetry(
    cfg: TelemetryConfig,
    *,
    instance_id: str = "",
    tracer_provider: TracerProvider | None = None,
) -> TelemetryHandle:
    """初始化本进程 OTel 运行态;未启用或未配端点时设为 no-op。"""
    global _active
    if tracer_provider is not None:
        handle = TelemetryHandle(cfg, tracer_provider, owns_provider=False)
        _active = handle
        return handle
    if not cfg.enabled or not cfg.otlp_endpoint:
        handle = TelemetryHandle(cfg, None, owns_provider=False)
        _active = None
        return handle
    provider = TracerProvider(resource=build_resource(cfg, instance_id=instance_id))
    exporter = OTLPSpanExporter(endpoint=cfg.otlp_endpoint, headers=build_otlp_headers(cfg))
    provider.add_span_processor(BatchSpanProcessor(exporter, max_export_batch_size=cfg.export_batch_size))
    handle = TelemetryHandle(cfg, provider, owns_provider=True)
    _active = handle
    return handle


def shutdown_telemetry(handle: TelemetryHandle | None) -> None:
    """优雅刷盘并关闭自有 TracerProvider;任何异常 fail-open。"""
    global _active
    if handle is None:
        return
    if _active is handle:
        _active = None
    if handle.owns_provider and handle.provider is not None:
        try:
            handle.provider.shutdown()
        except Exception:
            logger.warning("telemetry shutdown failed", exc_info=True)


def _runtime() -> TelemetryHandle | None:
    h = _active
    return h if (h is not None and h.provider is not None) else None


def _app_key(cfg: TelemetryConfig, key: str) -> str:
    return f"opik.metadata.app.{key}" if cfg.attribute_mode == "opik" else f"app.{key}"


def _truncate(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit] + "\n[truncated]"


def _strip_data_urls(obj: Any) -> Any:
    """递归脱敏 data:image/...;base64,... 为 "[image]",杜绝 base64 落入 OTel Span。"""
    if isinstance(obj, str):
        return "[image]" if obj.startswith("data:image/") and ";base64," in obj[:64] else obj
    if isinstance(obj, list):
        return [_strip_data_urls(item) for item in obj]
    if isinstance(obj, dict):
        return {k: _strip_data_urls(v) for k, v in obj.items()}
    return obj


def _dump_json(obj: Any, limit: int) -> str:
    return _truncate(json.dumps(_strip_data_urls(obj), ensure_ascii=False, default=str), limit)


def _set(span, key: str, value: Any) -> None:
    if span is None or value is None:
        return
    try:
        span.set_attribute(key, value)
    except Exception:
        logger.debug("telemetry set_attribute failed for %s", key, exc_info=True)


def _set_app(span, cfg: TelemetryConfig, key: str, value: Any) -> None:
    _set(span, _app_key(cfg, key), value)


def _set_error(span, message: str | None, *, error_type: str = "error") -> None:
    if span is None:
        return
    try:
        span.set_status(Status(StatusCode.ERROR, (message or error_type)[:500]))
        span.set_attribute("error.type", error_type)
    except Exception:
        logger.debug("telemetry set_error failed", exc_info=True)


class RunTrace:
    """单次 Run 的根 Span 句柄:收集工具成功率并在终局上报 gen_ai.evaluation.result。"""

    def __init__(self, span=None, cfg: TelemetryConfig | None = None):
        self._span = span
        self._cfg = cfg
        self._finished = False
        self._tool_total = 0
        self._tool_ok = 0

    def record_tool_outcome(self, ok: bool) -> None:
        self._tool_total += 1
        if ok:
            self._tool_ok += 1

    def mark_compacted(self) -> None:
        _set(self._span, "gen_ai.conversation.compacted", True)

    def _add_eval(self, name: str, value: float, label: str, explanation: str) -> None:
        if self._span is None:
            return
        try:
            self._span.add_event(
                "gen_ai.evaluation.result",
                {
                    "gen_ai.evaluation.name": name,
                    "gen_ai.evaluation.score.value": float(value),
                    "gen_ai.evaluation.score.label": label,
                    "gen_ai.evaluation.explanation": explanation[:500],
                },
            )
        except Exception:
            logger.debug("telemetry add_eval failed for %s", name, exc_info=True)

    def finish(
        self,
        status: str,
        *,
        error: str | None = None,
        output: str | None = None,
        max_turns_exceeded: bool = False,
    ) -> None:
        if self._finished or self._span is None or self._cfg is None:
            return
        self._finished = True
        cfg = self._cfg
        _set_app(self._span, cfg, "status", status)
        if cfg.capture_content and output:
            _set(
                self._span,
                "output",
                _dump_json({"messages": [{"role": "assistant", "content": output}]}, cfg.max_attr_chars),
            )
        if status == "failed":
            _set_error(
                self._span,
                error,
                error_type="max_turns_exceeded" if max_turns_exceeded else "run_failed",
            )
        self._add_eval(
            "within_max_turns",
            0.0 if max_turns_exceeded else 1.0,
            "fail" if max_turns_exceeded else "pass",
            error or "ok",
        )
        succeeded = status == "completed"
        self._add_eval(
            "run_succeeded",
            1.0 if succeeded else 0.0,
            "pass" if succeeded else "fail",
            error or status,
        )
        if self._tool_total > 0:
            rate = self._tool_ok / self._tool_total
            self._add_eval(
                "tool_success_rate",
                rate,
                "pass" if rate == 1.0 else "partial" if rate > 0 else "fail",
                f"{self._tool_ok}/{self._tool_total} tools succeeded",
            )


class ToolTrace:
    """单次工具调用的 Span 句柄:支持 5s 原地转后台标记与结果落盘。"""

    def __init__(self, span=None, cfg: TelemetryConfig | None = None):
        self._span = span
        self._cfg = cfg
        self._recorded = False

    def mark_backgrounded(self, task_id: str) -> None:
        if self._span is None or self._cfg is None:
            return
        _set_app(self._span, self._cfg, "tool.backgrounded", True)
        _set_app(self._span, self._cfg, "task.id", task_id)

    def record_result(self, ok: bool, *, value: Any = None, error: str | None = None) -> None:
        if self._recorded:
            return
        self._recorded = True
        run_trace = _current_run_trace.get()
        if run_trace is not None:
            run_trace.record_tool_outcome(ok)
        if self._span is None or self._cfg is None:
            return
        if self._cfg.capture_content:
            payload = value if ok else {"error": error or "tool failed"}
            _set(self._span, "gen_ai.tool.call.result", _dump_json(payload, self._cfg.max_attr_chars))
        if not ok:
            _set_error(self._span, error, error_type="tool_error")


class SubagentTrace:
    """单轮 SubAgent 执行的 Span 句柄。"""

    def __init__(self, span=None, cfg: TelemetryConfig | None = None):
        self._span = span
        self._cfg = cfg

    def finish(self, output: str | None = None, *, error: str | None = None) -> None:
        if self._span is None or self._cfg is None:
            return
        if self._cfg.capture_content and output:
            _set(
                self._span,
                "output",
                _dump_json({"messages": [{"role": "assistant", "content": output}]}, self._cfg.max_attr_chars),
            )
        if error:
            _set_error(self._span, error, error_type="subagent_failed")


_NOOP_RUN = RunTrace()
_NOOP_TOOL = ToolTrace()
_NOOP_SUBAGENT = SubagentTrace()


@contextmanager
def trace_run(state, *, mode: str = "sandbox", parent_context: Any = None):
    """包裹一次主 Run 执行;默认以空 Context 启动新 Root Span,A2A 信任模式下续接父 Trace。"""
    rt = _runtime()
    if rt is None:
        yield _NOOP_RUN
        return
    cfg = rt.config
    ctx = Context()
    links: list[Link] = []
    if parent_context is not None:
        if cfg.a2a_trust_incoming_trace and getattr(state, "trigger", "") == "a2a":
            ctx = parent_context
        else:
            sc = trace.get_current_span(parent_context).get_span_context()
            if sc.is_valid:
                links.append(Link(sc))

    tracer = rt.provider.get_tracer(SCOPE_RUNTIME)
    with tracer.start_as_current_span("invoke_agent", context=ctx, links=links or None) as span:
        trigger = getattr(state, "trigger", "user")
        agent_id = getattr(state, "agent_id", "")
        session_id = getattr(state, "session_id", "")
        run_id = getattr(state, "run_id", "")
        prompt = getattr(state, "prompt", "")
        _set(span, "gen_ai.operation.name", "invoke_agent")
        _set(span, "gen_ai.conversation.id", session_id)
        _set(span, "thread_id", session_id)
        _set(span, "gen_ai.agent.id", agent_id)
        _set(span, "opik.tags", [f"agent:{agent_id}", f"trigger:{trigger}", f"mode:{mode}"])
        _set(span, "opik.thread_tags", [f"agent:{agent_id}", f"mode:{mode}"])
        _set_app(span, cfg, "run_id", run_id)
        _set_app(span, cfg, "trigger", trigger)
        _set_app(span, cfg, "workspace.mode", mode)
        if cfg.capture_content and prompt:
            _set(
                span,
                "input",
                _dump_json({"messages": [{"role": "user", "content": prompt}]}, cfg.max_attr_chars),
            )
        handle = RunTrace(span, cfg)
        token = _current_run_trace.set(handle)
        try:
            yield handle
        finally:
            _current_run_trace.reset(token)


@contextmanager
def trace_compaction(*, session_id: str, run_id: str, tokens_before: int, boundary_seq: int):
    """包裹上下文压缩过程;内部摘要 LLM 调用自动嵌套于此 Span 下。"""
    rt = _runtime()
    if rt is None:
        yield
        return
    cfg = rt.config
    run_trace = _current_run_trace.get()
    if run_trace is not None:
        run_trace.mark_compacted()
    tracer = rt.provider.get_tracer(SCOPE_RUNTIME)
    with tracer.start_as_current_span("agent.compaction") as span:
        _set(span, "gen_ai.conversation.id", session_id)
        _set(span, "gen_ai.conversation.compacted", True)
        _set_app(span, cfg, "run_id", run_id)
        _set_app(span, cfg, "compaction.boundary_seq", boundary_seq)
        _set_app(span, cfg, "compaction.tokens_before", tokens_before)
        yield


async def trace_llm_stream(
    model: str,
    provider: str,
    wire_messages: list,
    tools: list | None,
    events: AsyncIterator,
) -> AsyncIterator:
    """流式观察一次模型调用,记录 TTFT、细分 token 用量及起止消息。"""
    rt = _runtime()
    if rt is None:
        async for ev in events:
            yield ev
        return
    cfg = rt.config
    tracer = rt.provider.get_tracer(SCOPE_LLM)
    started = time.monotonic()
    first_chunk_recorded = False
    text_parts: list[str] = []
    tool_calls: dict[int, dict[str, Any]] = {}
    with tracer.start_as_current_span(f"chat {model}") as span:
        _set(span, "gen_ai.operation.name", "chat")
        _set(span, "gen_ai.request.model", model)
        if provider:
            _set(span, "gen_ai.provider.name", provider)
            _set(span, "gen_ai.system", provider)
        if cfg.capture_content:
            _set(span, "input", _dump_json({"messages": wire_messages}, cfg.max_attr_chars))
        try:
            async for ev in events:
                cls = type(ev).__name__
                if not first_chunk_recorded and cls in ("TextDelta", "ToolCallDelta"):
                    first_chunk_recorded = True
                    _set(span, "gen_ai.response.time_to_first_chunk", round(time.monotonic() - started, 6))
                if cfg.capture_content:
                    if cls == "TextDelta":
                        text_parts.append(ev.content)
                    elif cls == "ToolCallDelta":
                        slot = tool_calls.setdefault(ev.index, {"id": "", "name": "", "arguments": []})
                        if ev.id:
                            slot["id"] = ev.id
                        if ev.name:
                            slot["name"] = ev.name
                        slot["arguments"].append(ev.args_fragment)
                if cls == "Finish":
                    _set(span, "gen_ai.response.finish_reasons", [ev.reason])
                    _set(span, "gen_ai.response.model", getattr(ev, "response_model", None))
                    _set(span, "gen_ai.usage.input_tokens", getattr(ev, "input_tokens", None))
                    _set(span, "gen_ai.usage.output_tokens", getattr(ev, "output_tokens", None))
                    _set(span, "gen_ai.usage.total_tokens", getattr(ev, "total_tokens", None))
                    _set(span, "gen_ai.usage.cache_read.input_tokens", getattr(ev, "cache_read_tokens", None))
                    _set(span, "gen_ai.usage.reasoning.output_tokens", getattr(ev, "reasoning_tokens", None))
                yield ev
            if cfg.capture_content:
                assistant_msg: dict[str, Any] = {"role": "assistant", "content": "".join(text_parts) or None}
                if tool_calls:
                    assistant_msg["tool_calls"] = [
                        {
                            "id": tc["id"],
                            "type": "function",
                            "function": {"name": tc["name"], "arguments": "".join(tc["arguments"])},
                        }
                        for _, tc in sorted(tool_calls.items())
                    ]
                _set(span, "output", _dump_json({"messages": [assistant_msg]}, cfg.max_attr_chars))
        except Exception as exc:
            span.record_exception(exc)
            _set_error(span, str(exc), error_type=type(exc).__name__)
            raise


@contextmanager
def trace_tool(name: str, args: dict, *, tool_call_id: str | None = None, source: str = "llm"):
    """包裹单次工具执行(含 codemode 嵌套回调与 5s 转后台协程)。"""
    rt = _runtime()
    if rt is None:
        yield _NOOP_TOOL
        return
    cfg = rt.config
    tracer = rt.provider.get_tracer(SCOPE_TOOLS)
    with tracer.start_as_current_span(f"execute_tool {name}") as span:
        _set(span, "gen_ai.operation.name", "execute_tool")
        _set(span, "gen_ai.tool.name", name)
        _set(span, "gen_ai.tool.call.id", tool_call_id)
        _set_app(span, cfg, "tool.source", source)
        if cfg.capture_content:
            _set(span, "gen_ai.tool.call.arguments", _dump_json(args, cfg.max_attr_chars))
        yield ToolTrace(span, cfg)


@contextmanager
def trace_subagent(
    *,
    name: str,
    subagent_id: str,
    sub_run_id: str,
    task_id: str,
    turn: int,
    agent_id: str,
):
    """包裹单轮 SubAgent 执行,自动挂在父 execute_tool sub_agent Span 下。"""
    rt = _runtime()
    if rt is None:
        yield _NOOP_SUBAGENT
        return
    cfg = rt.config
    tracer = rt.provider.get_tracer(SCOPE_RUNTIME)
    with tracer.start_as_current_span("invoke_agent.subagent") as span:
        _set(span, "gen_ai.operation.name", "invoke_agent")
        _set(span, "gen_ai.agent.id", agent_id)
        _set(span, "gen_ai.agent.name", name)
        _set(span, "gen_ai.conversation.id", subagent_id)
        _set_app(span, cfg, "subagent.id", subagent_id)
        _set_app(span, cfg, "subagent.turn", turn)
        _set_app(span, cfg, "run_id", sub_run_id)
        _set_app(span, cfg, "task.id", task_id)
        yield SubagentTrace(span, cfg)


def record_a2a_attrs(
    *,
    method: str | None = None,
    task_id: str | None = None,
    state: str | None = None,
    message_id: str | None = None,
    call_depth: int | None = None,
) -> None:
    """向当前活跃 Span 补充标准 a2a.* 与调用深度属性。"""
    rt = _runtime()
    if rt is None:
        return
    span = trace.get_current_span()
    if not span.get_span_context().is_valid:
        return
    _set(span, "a2a.method.name", method)
    _set(span, "a2a.task.id", task_id)
    _set(span, "a2a.task.state", state)
    _set(span, "a2a.message.id", message_id)
    if call_depth is not None:
        _set_app(span, rt.config, "a2a.call_depth", call_depth)


def inject_trace_headers(headers: dict[str, str]) -> dict[str, str]:
    """向出站 HTTP 头注入 W3C traceparent / tracestate。"""
    if _runtime() is None:
        return headers
    try:
        _PROPAGATOR.inject(headers)
    except Exception:
        logger.debug("telemetry inject_trace_headers failed", exc_info=True)
    return headers


def extract_trace_context(headers: Mapping[str, str]) -> Any | None:
    """从入站 HTTP 头提取 W3C 上下文;无有效远程 Span 时返回 None。"""
    if _runtime() is None:
        return None
    try:
        lowered = {k.lower(): v for k, v in headers.items()}
        ctx = _PROPAGATOR.extract(lowered)
        return ctx if trace.get_current_span(ctx).get_span_context().is_valid else None
    except Exception:
        logger.debug("telemetry extract_trace_context failed", exc_info=True)
        return None
