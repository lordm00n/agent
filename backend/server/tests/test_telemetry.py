"""telemetry 模块单元测试:OTLP Header/Resource、四层命名空间、语义包装器、内容开关与 A2A 透传。"""

import json
from types import SimpleNamespace as NS

import pytest
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from server.llm.openai_client import Finish, TextDelta, ToolCallDelta
from server.settings import TelemetryConfig
from server.telemetry import (
    SCOPE_LLM,
    SCOPE_RUNTIME,
    SCOPE_TOOLS,
    build_otlp_headers,
    build_resource,
    configure_telemetry,
    extract_trace_context,
    inject_trace_headers,
    record_a2a_attrs,
    shutdown_telemetry,
    trace_compaction,
    trace_llm_stream,
    trace_run,
    trace_subagent,
    trace_tool,
)


def _setup_memory(cfg: TelemetryConfig | None = None, instance_id: str = "inst-1"):
    cfg = cfg or TelemetryConfig(enabled=True, otlp_endpoint="http://opik.test/v1/traces")
    exporter = InMemorySpanExporter()
    provider = TracerProvider(resource=build_resource(cfg, instance_id=instance_id))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    handle = configure_telemetry(cfg, instance_id=instance_id, tracer_provider=provider)
    return exporter, provider, handle


# Opik OTLP 鉴权头:Authorization 直放裸 API Key(严禁带 Bearer 前缀),缺省 workspace 不输出
def test_build_otlp_headers_no_bearer_prefix():
    cfg = TelemetryConfig(enabled=True, api_key="opik-raw-key", workspace="team-a", project_name="superagent")
    headers = build_otlp_headers(cfg)
    assert headers == {
        "Authorization": "opik-raw-key",
        "Comet-Workspace": "team-a",
        "projectName": "superagent",
    }
    assert not headers["Authorization"].startswith("Bearer ")

    local_cfg = TelemetryConfig(enabled=True, project_name="local-proj")
    assert build_otlp_headers(local_cfg) == {"projectName": "local-proj"}


# Resource 命名空间:包含 service.*、deployment.environment.name 与 opik.project_name(防分批导出断链)
def test_build_resource_attributes():
    cfg = TelemetryConfig(
        enabled=True,
        project_name="superagent",
        environment="staging",
        service_name="agent-backend",
        service_namespace="dsh",
        service_version="abc1234",
    )
    attrs = dict(build_resource(cfg, instance_id="pod-42").attributes)
    assert attrs["service.namespace"] == "dsh"
    assert attrs["service.name"] == "agent-backend"
    assert attrs["service.version"] == "abc1234"
    assert attrs["service.instance.id"] == "pod-42"
    assert attrs["deployment.environment.name"] == "staging"
    assert attrs["opik.project_name"] == "superagent"


# 默认关闭(enabled=False)时所有包装器均为 no-op,不产生 Span 也不影响流事件透传
async def test_disabled_telemetry_is_noop():
    handle = configure_telemetry(TelemetryConfig(enabled=False))
    try:
        state = NS(run_id="r1", session_id="s1", agent_id="a1", trigger="user", prompt="hi")
        with trace_run(state, mode="sandbox") as rt:
            async def _gen():
                yield TextDelta("ok")
                yield Finish(reason="stop", total_tokens=5)

            events = [e async for e in trace_llm_stream("gpt-4o-mini", "openai", [], [], _gen())]
            with trace_tool("read", {"path": "a.py"}, tool_call_id="c1") as tt:
                tt.mark_backgrounded("t1")
                tt.record_result(True, value={"text": "x"})
            rt.finish("completed", output="ok")
        assert events == [TextDelta("ok"), Finish(reason="stop", total_tokens=5)]
        headers = {"Authorization": "Bearer x"}
        assert inject_trace_headers(headers) == {"Authorization": "Bearer x"}
        assert extract_trace_context(headers) is None
    finally:
        shutdown_telemetry(handle)


# 主 Run + 嵌套 LLM / 工具 / 压缩 / SubAgent:验证 Root Span、4 个 Scope、opik.metadata.app.* 与终局评测事件
async def test_full_span_tree_namespaces_and_eval_events():
    exporter, _provider, handle = _setup_memory()
    try:
        state = NS(run_id="run-1", session_id="sess-1", agent_id="agent-1", trigger="user", prompt="帮我改代码")
        with trace_run(state, mode="sandbox") as rt:
            with trace_compaction(session_id="sess-1", run_id="run-1", tokens_before=90000, boundary_seq=12):
                async def _sum_gen():
                    yield TextDelta("summary")
                    yield Finish(reason="stop", total_tokens=150, input_tokens=100, output_tokens=50)

                _ = [e async for e in trace_llm_stream("gpt-4o-mini", "openai", [{"role": "user", "content": "old"}], [], _sum_gen())]

            async def _chat_gen():
                yield TextDelta("let me read")
                yield ToolCallDelta(index=0, id="call_1", name="read", args_fragment='{"path":"a.py"}')
                yield Finish(
                    reason="tool_calls",
                    total_tokens=200,
                    input_tokens=140,
                    output_tokens=60,
                    cache_read_tokens=20,
                    reasoning_tokens=10,
                    response_model="gpt-4o-mini-2026",
                )

            _ = [e async for e in trace_llm_stream("gpt-4o-mini", "openai", [{"role": "user", "content": "hi"}], [], _chat_gen())]

            with trace_tool("read", {"path": "a.py"}, tool_call_id="call_1", source="llm") as tt:
                tt.record_result(True, value={"content": "hello"})

            with trace_tool("bash", {"cmd": "sleep 6"}, tool_call_id="call_2", source="llm") as bt:
                bt.mark_backgrounded("task-9")
                bt.record_result(False, error="exit 1")

            with trace_tool("sub_agent", {"name": "tester", "task": "run pytest"}, tool_call_id="call_3") as st:
                with trace_subagent(
                    name="tester", subagent_id="sub-1", sub_run_id="srun-1",
                    task_id="task-sub", turn=1, agent_id="agent-1",
                ) as sub_t:
                    sub_t.finish("all green")
                st.record_result(True, value={"status": "backgrounded"})

            rt.finish("completed", output="已改完")
    finally:
        shutdown_telemetry(handle)

    spans = exporter.get_finished_spans()
    by_name = {s.name: s for s in spans}
    root = by_name["invoke_agent"]
    assert root.parent is None
    assert root.instrumentation_scope.name == SCOPE_RUNTIME
    assert root.attributes["gen_ai.operation.name"] == "invoke_agent"
    assert root.attributes["gen_ai.conversation.id"] == "sess-1"
    assert root.attributes["thread_id"] == "sess-1"
    assert root.attributes["gen_ai.agent.id"] == "agent-1"
    assert root.attributes["gen_ai.conversation.compacted"] is True
    assert list(root.attributes["opik.tags"]) == ["agent:agent-1", "trigger:user", "mode:sandbox"]
    assert list(root.attributes["opik.thread_tags"]) == ["agent:agent-1", "mode:sandbox"]
    assert root.attributes["opik.metadata.app.run_id"] == "run-1"
    assert root.attributes["opik.metadata.app.trigger"] == "user"
    assert root.attributes["opik.metadata.app.workspace.mode"] == "sandbox"
    assert json.loads(root.attributes["input"]) == {"messages": [{"role": "user", "content": "帮我改代码"}]}
    assert json.loads(root.attributes["output"]) == {"messages": [{"role": "assistant", "content": "已改完"}]}

    evals = {
        e.attributes["gen_ai.evaluation.name"]: e.attributes["gen_ai.evaluation.score.value"]
        for e in root.events
        if e.name == "gen_ai.evaluation.result"
    }
    assert evals["within_max_turns"] == 1.0
    assert evals["run_succeeded"] == 1.0
    assert evals["tool_success_rate"] == pytest.approx(2 / 3)

    # 所有子 Span 同属一条 Trace
    assert all(s.context.trace_id == root.context.trace_id for s in spans)

    # 压缩 Span 及其嵌套摘要 LLM Span
    comp = by_name["agent.compaction"]
    assert comp.parent.span_id == root.context.span_id
    assert comp.attributes["opik.metadata.app.compaction.boundary_seq"] == 12
    llm_spans = [s for s in spans if s.instrumentation_scope.name == SCOPE_LLM]
    assert len(llm_spans) == 2
    sum_llm, main_llm = llm_spans
    assert sum_llm.parent.span_id == comp.context.span_id
    assert main_llm.parent.span_id == root.context.span_id
    assert main_llm.attributes["gen_ai.operation.name"] == "chat"
    assert main_llm.attributes["gen_ai.provider.name"] == "openai"
    assert main_llm.attributes["gen_ai.request.model"] == "gpt-4o-mini"
    assert main_llm.attributes["gen_ai.response.model"] == "gpt-4o-mini-2026"
    assert main_llm.attributes["gen_ai.usage.input_tokens"] == 140
    assert main_llm.attributes["gen_ai.usage.output_tokens"] == 60
    assert main_llm.attributes["gen_ai.usage.cache_read.input_tokens"] == 20
    assert main_llm.attributes["gen_ai.usage.reasoning.output_tokens"] == 10
    assert main_llm.attributes["gen_ai.response.time_to_first_chunk"] >= 0.0

    # 工具 Span(含后台接管与错误状态)与 SubAgent 嵌套
    bash_span = by_name["execute_tool bash"]
    assert bash_span.instrumentation_scope.name == SCOPE_TOOLS
    assert bash_span.attributes["opik.metadata.app.tool.backgrounded"] is True
    assert bash_span.attributes["opik.metadata.app.task.id"] == "task-9"
    assert bash_span.status.status_code == StatusCode.ERROR

    sub_tool = by_name["execute_tool sub_agent"]
    sub_span = by_name["invoke_agent.subagent"]
    assert sub_span.parent.span_id == sub_tool.context.span_id
    assert sub_span.attributes["opik.metadata.app.subagent.id"] == "sub-1"
    assert sub_span.attributes["opik.metadata.app.subagent.turn"] == 1


# attribute_mode="otel"、capture_content=False 与 max_attr_chars 截断保护
async def test_otel_attribute_mode_no_content_and_truncation():
    cfg = TelemetryConfig(
        enabled=True,
        otlp_endpoint="http://opik.test/v1/traces",
        attribute_mode="otel",
        capture_content=False,
    )
    exporter, _p, handle = _setup_memory(cfg)
    try:
        state = NS(run_id="r2", session_id="s2", agent_id="a2", trigger="user", prompt="secret prompt")
        with trace_run(state, mode="local") as rt:
            with trace_tool("read", {"path": "secret.env"}, tool_call_id="c1") as tt:
                tt.record_result(True, value={"secret": "top-secret"})
            rt.finish("failed", error="max turns (30) exceeded", output="secret reply", max_turns_exceeded=True)
    finally:
        shutdown_telemetry(handle)

    by_name = {s.name: s for s in exporter.get_finished_spans()}
    root = by_name["invoke_agent"]
    assert root.attributes["app.run_id"] == "r2"
    assert "opik.metadata.app.run_id" not in root.attributes
    assert "input" not in root.attributes and "output" not in root.attributes
    assert root.status.status_code == StatusCode.ERROR
    evals = {e.attributes["gen_ai.evaluation.name"]: e.attributes["gen_ai.evaluation.score.value"] for e in root.events}
    assert evals["within_max_turns"] == 0.0
    assert evals["run_succeeded"] == 0.0

    tool_span = by_name["execute_tool read"]
    assert "gen_ai.tool.call.arguments" not in tool_span.attributes
    assert "gen_ai.tool.call.result" not in tool_span.attributes

    # 截断保护:超过 max_attr_chars 时截断并附加 [truncated]
    trunc_cfg = TelemetryConfig(enabled=True, otlp_endpoint="http://opik.test/v1/traces", max_attr_chars=64)
    exporter2, _p2, handle2 = _setup_memory(trunc_cfg)
    try:
        with trace_tool("bash", {"cmd": "x" * 200}, tool_call_id="c2") as tt:
            tt.record_result(True, value="y" * 200)
    finally:
        shutdown_telemetry(handle2)
    t_span = exporter2.get_finished_spans()[0]
    assert t_span.attributes["gen_ai.tool.call.arguments"].endswith("[truncated]")
    assert t_span.attributes["gen_ai.tool.call.result"].endswith("[truncated]")


# A2A W3C traceparent 透传:信任模式续接同一 trace_id,非信任模式另建 Root Span 并附 Span Link
def test_a2a_trace_propagation_trust_and_untrusted_link():
    # 1. 信任模式(同集群)
    exporter, _p, handle = _setup_memory(
        TelemetryConfig(enabled=True, otlp_endpoint="http://opik.test/v1/traces", a2a_trust_incoming_trace=True)
    )
    try:
        parent_state = NS(run_id="r-parent", session_id="s-parent", agent_id="a1", trigger="user", prompt="delegate")
        with trace_run(parent_state) as prt:
            with trace_tool("a2a_call_agent", {"target_agent_id": "a2"}, tool_call_id="c-a2a") as tt:
                record_a2a_attrs(method="message/stream", task_id="r-child", state="completed", call_depth=1)
                headers = inject_trace_headers({})
                assert "traceparent" in headers
                parent_ctx = extract_trace_context(headers)
                child_state = NS(run_id="r-child", session_id="s-child", agent_id="a2", trigger="a2a", prompt="subtask")
                with trace_run(child_state, parent_context=parent_ctx) as crt:
                    crt.finish("completed", output="done")
                tt.record_result(True, value={"status": "completed"})
            prt.finish("completed", output="all done")
    finally:
        shutdown_telemetry(handle)

    spans = exporter.get_finished_spans()
    child_span = next(s for s in spans if s.attributes.get("opik.metadata.app.run_id") == "r-child")
    tool_span = next(s for s in spans if s.name == "execute_tool a2a_call_agent")
    parent_span = next(s for s in spans if s.attributes.get("opik.metadata.app.run_id") == "r-parent")
    assert child_span.context.trace_id == parent_span.context.trace_id
    assert child_span.parent.span_id == tool_span.context.span_id
    assert tool_span.attributes["a2a.method.name"] == "message/stream"
    assert tool_span.attributes["a2a.task.id"] == "r-child"

    # 2. 非信任模式(外部调用方):新建 Root Span + Span Link
    exporter2, _p2, handle2 = _setup_memory(
        TelemetryConfig(enabled=True, otlp_endpoint="http://opik.test/v1/traces", a2a_trust_incoming_trace=False)
    )
    try:
        parent_state = NS(run_id="r-ext", session_id="s-ext", agent_id="a1", trigger="user", prompt="ext")
        with trace_run(parent_state) as prt:
            headers = inject_trace_headers({})
            incoming = extract_trace_context(headers)
            child_state = NS(run_id="r-in", session_id="s-in", agent_id="a2", trigger="a2a", prompt="sub")
            with trace_run(child_state, parent_context=incoming) as crt:
                crt.finish("completed")
            prt.finish("completed")
    finally:
        shutdown_telemetry(handle2)

    spans2 = exporter2.get_finished_spans()
    ext_span = next(s for s in spans2 if s.attributes.get("opik.metadata.app.run_id") == "r-ext")
    in_span = next(s for s in spans2 if s.attributes.get("opik.metadata.app.run_id") == "r-in")
    assert in_span.parent is None
    assert in_span.context.trace_id != ext_span.context.trace_id
    assert len(in_span.links) == 1
    assert in_span.links[0].context.trace_id == ext_span.context.trace_id


# fail-open 容错:exporter 抛异常时绝不打断业务执行
def test_exporter_failure_is_fail_open():
    class _BrokenExporter(SpanExporter):
        def export(self, spans):
            raise RuntimeError("opik unreachable 503")

        def shutdown(self):
            pass

    cfg = TelemetryConfig(enabled=True, otlp_endpoint="http://opik.test/v1/traces")
    provider = TracerProvider(resource=build_resource(cfg))
    provider.add_span_processor(SimpleSpanProcessor(_BrokenExporter()))
    handle = configure_telemetry(cfg, tracer_provider=provider)
    try:
        state = NS(run_id="r-err", session_id="s-err", agent_id="a1", trigger="user", prompt="hi")
        with trace_run(state) as rt:
            rt.finish("completed", output="ok")
    finally:
        shutdown_telemetry(handle)


# 端到端集成:RunManager + ToolDispatcher(并行/嵌套 codemode/5s adopt 转后台) + task_wakeup 同 Thread 新 Trace
async def test_integration_run_manager_tools_adopt_and_wakeup(session_factory, tmp_path):
    import asyncio
    from fakeredis import FakeAsyncRedis
    from server.agent.runner import RunManager
    from server.agent.tasks import BackgroundTaskManager
    from server.auth.password import hash_password
    from server.db import agents as agent_store
    from server.db import users as user_store
    from server.settings import load_settings
    from server.tools.dispatcher import ExecutionContext, Tool, ToolDispatcher
    from server.tools.registry import ToolRegistry

    exporter, _p, handle = _setup_memory()
    redis = FakeAsyncRedis()
    bg_release = asyncio.Event()
    turn_idx = 0

    class _FakeLLM:
        async def stream(self, messages, tools):
            nonlocal turn_idx
            turn_idx += 1
            if turn_idx == 1:
                yield ToolCallDelta(0, "c_nested", "outer", "{}")
                yield ToolCallDelta(1, "c_bg", "slow_bg", "{}")
                yield Finish(reason="tool_calls", total_tokens=50, input_tokens=30, output_tokens=20)
            elif turn_idx == 2:
                yield TextDelta("main done")
                yield Finish(reason="stop", total_tokens=40, input_tokens=25, output_tokens=15)
            else:
                yield TextDelta("wakeup done")
                yield Finish(reason="stop", total_tokens=30, input_tokens=20, output_tokens=10)

    async with session_factory() as s:
        user = await user_store.create_user(s, "u-tel", hash_password("pw"))
        agent = await agent_store.create_agent(s, name="A1")

    settings = load_settings()
    tm = BackgroundTaskManager(session_factory=session_factory, instance_id="inst-1", redis_client=redis)
    dispatcher_holder: dict = {}

    async def _outer_fn(_args):
        # 模拟 codemode 嵌套回调同一 ToolDispatcher(source="codemode")
        out = await dispatcher_holder["disp"].dispatch("inner", {"k": 1}, source="codemode")
        return {"nested": out.value}

    async def _inner_fn(args):
        return {"echo": args["k"]}

    async def _slow_bg_fn(_args):
        await bg_release.wait()
        return {"bg": "finished"}

    disp = ToolDispatcher(ExecutionContext(
        user_id=user.id, agent_id=agent.id, session_id="", run_id="",
        task_manager=tm, settings=settings,
    ))
    disp.register(Tool("outer", "outer", {"type": "object", "properties": {}}, _outer_fn, execution_mode="parallel"))
    disp.register(Tool("inner", "inner", {"type": "object", "properties": {"k": {"type": "integer"}}}, _inner_fn, execution_mode="parallel"))
    disp.register(Tool(
        "slow_bg", "slow", {"type": "object", "properties": {}}, _slow_bg_fn,
        execution_mode="parallel", backgroundable=True, background_timeout=0.05,
    ))
    dispatcher_holder["disp"] = disp
    reg = ToolRegistry(disp)

    rm = RunManager(
        session_factory=session_factory,
        llm=_FakeLLM(),
        registry=reg,
        workspace_root=str(tmp_path),
        settings=settings,
        task_manager=tm,
        instance_id="inst-1",
        redis_client=redis,
    )
    await rm.start()
    try:
        sid, rid = await rm.start_run(user.id, agent.id, None, "go", mode="sandbox")
        # 更新 dispatcher.context 里的 session_id/run_id 以便 adopt 正常登记
        disp.context = ExecutionContext(
            user_id=user.id, agent_id=agent.id, session_id=sid, run_id=rid,
            task_manager=tm, settings=settings,
        )
        # 等主 Run 结束(slow_bg 已在 50ms 后被 adopt)
        async for _seq, _ev in rm.subscribe(rid, 0):
            pass
        # 放行后台任务,触发 task_wakeup
        bg_release.set()
        for _ in range(100):
            runs_now = [s for s in exporter.get_finished_spans() if s.name == "invoke_agent"]
            if len(runs_now) >= 2:
                break
            await asyncio.sleep(0.05)
    finally:
        await rm.shutdown()
        await tm.shutdown()
        shutdown_telemetry(handle)

    spans = exporter.get_finished_spans()
    roots = [s for s in spans if s.name == "invoke_agent"]
    assert len(roots) == 2
    main_root = next(s for s in roots if s.attributes["opik.metadata.app.trigger"] == "user")
    wake_root = next(s for s in roots if s.attributes["opik.metadata.app.trigger"] == "task_wakeup")
    assert main_root.parent is None and wake_root.parent is None
    assert main_root.context.trace_id != wake_root.context.trace_id
    assert main_root.attributes["thread_id"] == sid
    assert wake_root.attributes["thread_id"] == sid

    # 嵌套 source="codemode" 自动成为 outer 工具的子 Span
    outer_span = next(s for s in spans if s.name == "execute_tool outer")
    inner_span = next(s for s in spans if s.name == "execute_tool inner")
    assert inner_span.parent.span_id == outer_span.context.span_id
    assert inner_span.attributes["opik.metadata.app.tool.source"] == "codemode"

    # 5s adopt 后台工具记录 backgrounded=True + task_id 且同属主 Run Trace
    bg_span = next(s for s in spans if s.name == "execute_tool slow_bg")
    assert bg_span.context.trace_id == main_root.context.trace_id
    assert bg_span.attributes["opik.metadata.app.tool.backgrounded"] is True
    assert bg_span.attributes["opik.metadata.app.task.id"]


# 端到端集成:create_app lifespan + A2A HTTP 跨 Agent 编排透传 W3C traceparent 到同一 trace_id
async def test_integration_app_lifespan_and_a2a_traceparent(session_factory, tmp_path):
    import asyncio
    import httpx
    from fakeredis import FakeAsyncRedis
    from server.api.app import create_app
    from server.auth.password import hash_password
    from server.db import agents as agent_store
    from server.db import users as user_store
    from server.settings import Settings, load_settings
    from server.tests.test_a2a_orchestrate import StreamingASGITransport

    exporter = InMemorySpanExporter()
    cfg = TelemetryConfig(enabled=True, otlp_endpoint="http://opik.test/v1/traces", a2a_trust_incoming_trace=True)
    provider = TracerProvider(resource=build_resource(cfg, instance_id="inst-a2a"))
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    redis = FakeAsyncRedis()

    async with session_factory() as s:
        user = await user_store.create_user(s, "u-a2a-tel", hash_password("pw"))
        child_agent = await agent_store.create_agent(s, name="Child")
        parent_agent = await agent_store.create_agent(s, name="Parent")
        await agent_store.replace_orchestrations(s, parent_agent.id, [child_agent.id])

    call_count = {"parent": 0}

    class _A2AFakeLLM:
        async def stream(self, messages, tools):
            has_a2a = any(t["function"]["name"] == "a2a_call_agent" for t in (tools or []))
            if has_a2a:
                call_count["parent"] += 1
                if call_count["parent"] == 1:
                    yield ToolCallDelta(
                        0, "call_a2a", "a2a_call_agent",
                        json.dumps({"target_agent_id": child_agent.id, "task": "do sub work"}),
                    )
                    yield Finish(reason="tool_calls", total_tokens=20)
                else:
                    yield TextDelta("parent finished")
                    yield Finish(reason="stop", total_tokens=20)
            else:
                yield TextDelta("child answered")
                yield Finish(reason="stop", total_tokens=15)

    settings = load_settings()
    settings = Settings(
        **{**settings.__dict__, "telemetry": cfg, "a2a_base_url": "http://testserver"}
    )
    app_holder: dict = {}

    def _http_factory():
        return httpx.AsyncClient(transport=StreamingASGITransport(app_holder["app"]))

    app = create_app(
        llm=_A2AFakeLLM(),
        settings=settings,
        session_factory=session_factory,
        redis_client=redis,
        instance_id="inst-a2a",
        a2a_http_client_factory=_http_factory,
        tracer_provider=provider,
    )
    app_holder["app"] = app

    async with app.router.lifespan_context(app):
        _sid, rid = await app.state.run_manager.start_run(user.id, parent_agent.id, None, "delegate work", mode="sandbox")
        async for _seq, _ev in app.state.run_manager.subscribe(rid, 0):
            pass

    spans = exporter.get_finished_spans()
    parent_root = next(s for s in spans if s.name == "invoke_agent" and s.attributes.get("gen_ai.agent.id") == parent_agent.id)
    child_root = next(s for s in spans if s.name == "invoke_agent" and s.attributes.get("gen_ai.agent.id") == child_agent.id)
    a2a_tool = next(s for s in spans if s.name == "execute_tool a2a_call_agent")
    assert parent_root.parent is None
    assert child_root.context.trace_id == parent_root.context.trace_id
    assert child_root.parent.span_id == a2a_tool.context.span_id
    assert a2a_tool.attributes["a2a.method.name"] == "message/stream"
    assert a2a_tool.attributes["a2a.task.id"]


# 端到端集成:RunContext 上下文压缩产出 agent.compaction Span 与嵌套摘要 LLM Span
async def test_integration_compaction_span_and_root_flag(session_factory):
    from server.agent.run_context import RunContext
    from server.agent.run_state import RunState
    from server.auth.password import hash_password
    from server.db import agents as agent_store
    from server.db import messages as msg_store
    from server.db import sessions as sess_store
    from server.db import users as user_store
    from server.settings import CompactionProfile

    exporter, _p, handle = _setup_memory()

    class _SummaryLLM:
        async def stream(self, messages, tools):
            async def _raw():
                yield TextDelta("## Goal\nsummarized")
                yield Finish(reason="stop", total_tokens=30, input_tokens=20, output_tokens=10)

            async for ev in trace_llm_stream("gpt-4o-mini", "openai", messages, tools, _raw()):
                yield ev

    async with session_factory() as s:
        user = await user_store.create_user(s, "u-comp", hash_password("pw"))
        agent = await agent_store.create_agent(s, name="AC")
        sess, run = await sess_store.create_session_and_run(
            s, user_id=user.id, agent_id=agent.id, title="t", prompt="p1",
            initial_messages=[{"role": "user", "content": "a" * 400}],
        )
        m2 = await msg_store.append_message(s, sess.id, run.id, {"role": "assistant", "content": "b" * 400}, usage_tokens=500)
        m3 = await msg_store.append_message(s, sess.id, run.id, {"role": "user", "content": "c" * 400})
        rows = await msg_store.list_session_messages(s, sess.id)

    msgs = [{"role": "system", "content": "sys"}, *[msg_store.message_to_dict(r) for r in rows]]
    seqs = [None, *[r.seq for r in rows]]
    state = RunState(run_id=run.id, session_id=sess.id, user_id=user.id, agent_id=agent.id, messages=msgs, seqs=seqs)

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _rw(_st, *, message=False):
        async with session_factory() as s:
            yield s

    async def _pub(_st, _ev):
        pass

    ctx = RunContext(
        state, session_factory=session_factory, llm=_SummaryLLM(), model="gpt-4o-mini",
        registry=None, profile=CompactionProfile(context_window=600, reserve_tokens=200, keep_recent_tokens=80),
        run_write=_rw, publish=_pub, owner_instance_id=None,
    )
    try:
        with trace_run(state) as rt:
            await ctx.before_request(state.messages)
            rt.finish("completed")
    finally:
        shutdown_telemetry(handle)

    spans = exporter.get_finished_spans()
    root = next(s for s in spans if s.name == "invoke_agent")
    comp = next(s for s in spans if s.name == "agent.compaction")
    llm_span = next(s for s in spans if s.instrumentation_scope.name == SCOPE_LLM)
    assert root.attributes["gen_ai.conversation.compacted"] is True
    assert comp.parent.span_id == root.context.span_id
    assert llm_span.parent.span_id == comp.context.span_id


# 端到端集成:run_subagent 产出嵌套在 execute_tool sub_agent 下的 invoke_agent.subagent Span
async def test_integration_subagent_nested_span(session_factory, tmp_path):
    from server.agent.subagent import run_subagent
    from server.auth.password import hash_password
    from server.db import agents as agent_store
    from server.db import sessions as sess_store
    from server.db import tasks as task_store
    from server.db import users as user_store
    from server.sandbox.workspace import LocalWorkspaceBackend, SandboxWorkspace
    from server.settings import load_settings

    exporter, _p, handle = _setup_memory()

    class _SubLLM:
        async def stream(self, messages, tools):
            async def _raw():
                yield TextDelta("subagent final answer")
                yield Finish(reason="stop", total_tokens=25, input_tokens=15, output_tokens=10)

            async for ev in trace_llm_stream("gpt-4o-mini", "openai", messages, tools, _raw()):
                yield ev

    async with session_factory() as s:
        user = await user_store.create_user(s, "u-sub-tel", hash_password("pw"))
        agent = await agent_store.create_agent(s, name="AS")
        parent_sess, parent_run = await sess_store.create_session_and_run(
            s, user_id=user.id, agent_id=agent.id, title="p", prompt="go",
            initial_messages=[{"role": "user", "content": "go"}],
        )
        sub_sess, sub_run = await sess_store.create_session_and_run(
            s, user_id=user.id, agent_id=agent.id, title="sub", prompt="do x",
            initial_messages=[{"role": "user", "content": "do x"}],
            trigger="subagent", parent_session_id=parent_sess.id, parent_agent_id=agent.id,
        )
        bg = await task_store.create_task(
            s, session_id=parent_sess.id, user_id=user.id, agent_id=agent.id,
            origin_run_id=parent_run.id, tool_call_id="c-sub", tool_name="sub_agent",
            args={"name": "worker", "task": "do x"}, owner_instance_id="inst-1",
        )

    ws = SandboxWorkspace(LocalWorkspaceBackend(str(tmp_path)))
    parent_state = NS(run_id=parent_run.id, session_id=parent_sess.id, agent_id=agent.id, trigger="user", prompt="go")
    try:
        with trace_run(parent_state) as prt:
            with trace_tool("sub_agent", {"name": "worker", "task": "do x"}, tool_call_id="c-sub") as st:
                res = await run_subagent(
                    task_id=bg.id, subagent_id=sub_sess.id, sub_run_id=sub_run.id,
                    name="worker", turn=1, session_id=parent_sess.id, user_id=user.id,
                    agent_id=agent.id, origin_run_id=parent_run.id, mode="sandbox",
                    workspace=ws, sandbox_handle=None, llm=_SubLLM(), agents_md_text="",
                    catalog=None, settings=load_settings(), session_factory=session_factory,
                    redis_client=None, owner_instance_id="inst-1",
                )
                st.record_result(True, value=res)
            prt.finish("completed")
    finally:
        shutdown_telemetry(handle)

    spans = exporter.get_finished_spans()
    sub_tool = next(s for s in spans if s.name == "execute_tool sub_agent")
    sub_span = next(s for s in spans if s.name == "invoke_agent.subagent")
    sub_llm = next(s for s in spans if s.instrumentation_scope.name == SCOPE_LLM)
    assert sub_span.parent.span_id == sub_tool.context.span_id
    assert sub_llm.parent.span_id == sub_span.context.span_id
    assert sub_span.attributes["opik.metadata.app.subagent.id"] == sub_sess.id
    assert json.loads(sub_span.attributes["output"])["messages"][0]["content"] == "subagent final answer"
