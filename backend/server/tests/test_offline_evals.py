"""离线评测契约：普通测试不下载题库、不调用模型、不连接 Opik。"""

import json
import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from evals.cases import business_cases, select, trials
from server.llm.openai_client import Finish, TextDelta, ToolCallDelta


# 收集题目前只加载评测目录的 .env；终端优先，缺文件时不向上读取后端配置。
def test_eval_dotenv(tmp_path, monkeypatch):
    from evals import conftest

    root = tmp_path / "evals"
    root.mkdir()
    (tmp_path / ".env").write_text("EVAL_API_KEY=backend\n")
    monkeypatch.setattr(conftest, "ROOT", root)
    monkeypatch.setattr(os, "environ", {"EVAL_MODEL": "ci"})
    conftest.pytest_configure()
    assert "EVAL_API_KEY" not in os.environ
    (root / ".env").write_text("EVAL_MODEL=file\nEVAL_SANDBOX_API_KEY=test\nGAIA_DIR=/data\nGAIA_SCORER=${GAIA_DIR}/scorer.py\n")
    conftest.pytest_configure()
    assert os.environ["EVAL_MODEL"] == "ci"
    assert os.environ["EVAL_SANDBOX_API_KEY"] == "test"
    assert os.environ["GAIA_SCORER"] == "/data/scorer.py"


# 两个固定子集按难度/领域分层，官方清单重排不换题，只有 τ³ 全量重复四次。
def test_profiles():
    sizes = {"gaia": {"1": 53, "2": 86, "3": 26}, "tau3": {"airline": 50, "retail": 114, "telecom": 114}}
    counts = {}
    for source, groups in sizes.items():
        rows = {k: [str(i) for i in range(n)] for k, n in groups.items()}
        previous = set()
        for profile in ("smoke", "regression", "full"):
            picked = select(source, rows, profile)
            assert picked == select(source, {k: v[::-1] for k, v in rows.items()}, profile)
            assert previous < set(picked)
            previous = set(picked)
            counts[profile] = counts.get(profile, 0) + len(picked) * trials(source, profile)
        rows[next(iter(rows))][0] = "1"
        with pytest.raises(ValueError):
            select(source, rows, "smoke")
    assert counts == {"smoke": 12, "regression": 60, "full": 1277}


# 修改期望只改变案例版本，不泄露题面、文件和判分内容。
def test_case_index(tmp_path):
    row = {"id": "case-1", "messages": ["private"], "expect": {"output_contains": ["secret"]}}
    file = tmp_path / "a.yaml"
    file.write_text(yaml.safe_dump([row]))
    first, = business_cases(tmp_path)
    assert "private" not in json.dumps(first.index) and "secret" not in json.dumps(first.index)
    row["expect"]["output_contains"] = ["changed"]
    file.write_text(yaml.safe_dump([row]))
    second, = business_cases(tmp_path)
    assert first.id == second.id and first.index != second.index
    file.write_text(yaml.safe_dump([row, row]))
    with pytest.raises(ValueError):
        business_cases(tmp_path)


# 非法案例必须在调用模型之前失败。
@pytest.mark.parametrize("patch", [
    {"messages": []}, {"files": {"../bad": "x"}}, {"files": {"/foo": "x"}},
    {"expect": {"typo": True}}, {"expect": {"required_tools": ["made_up"]}}, {"expect": {}},
])
def test_invalid_cases(tmp_path, patch):
    row = {"id": "test", "messages": ["go"], "expect": {"workspace_unchanged": True}, **patch}
    (tmp_path / "a.yaml").write_text(yaml.safe_dump([row]))
    with pytest.raises(ValueError):
        business_cases(tmp_path)


# 真 RunManager + 假模型：工作区预置、工具证据、多轮复用和文件差异都必须来自本次试验。
async def test_agent_session(tmp_path):
    from evals.agent import open_agent
    from server.settings import load_settings

    class Model:
        calls = 0

        async def stream(self, messages, tools):
            self.calls += 1
            if self.calls == 1:
                yield ToolCallDelta(0, "read1", "read", '{"path":"README.md"}')
                yield Finish("tool_calls", 5)
            else:
                assert any(m["role"] == "tool" and "Redis" in m["content"] for m in messages)
                yield TextDelta("Redis")
                yield Finish("stop", 3)

    case = next(c for c in business_cases() if c.id == "workspace.read-only")
    async with open_agent(tmp_path, load_settings(), llm=Model()) as agent:
        await agent.prepare(case.data["files"])
        first = await agent.run(case.data["messages"][0])
        second = await agent.run("再说一次")
        assert first.run_id != second.run_id and first.session_id == second.session_id
        assert first.output == second.output == "Redis"
        assert all((await agent.check(case.data["expect"])).values())
        await agent.workspace.write_text("other.txt", "changed")
        assert not (await agent.check(case.data["expect"]))["workspace_unchanged"]
    assert not list(tmp_path.rglob("test.db"))


# 真实模型不可使用本地模拟沙箱执行命令；创建 OpenSandbox 与生产一致不附加拒绝外联策略。
async def test_no_host_shell(tmp_path, monkeypatch):
    import opensandbox
    from unittest.mock import AsyncMock
    from evals.agent import open_agent
    from server.settings import Settings, load_settings

    with pytest.raises(ValueError, match="OpenSandbox"):
        async with open_agent(tmp_path, load_settings()):
            pytest.fail("host shell enabled")

    created = {}
    fake_sandbox = SimpleNamespace(
        files=SimpleNamespace(create_directories=AsyncMock()),
        destroy=AsyncMock(),
    )

    async def fake_create(image, **kwargs):
        created["image"] = image
        created["kwargs"] = kwargs
        return fake_sandbox

    monkeypatch.setattr(opensandbox.Sandbox, "create", fake_create)
    settings = Settings(
        api_key="sk", base_url=None, model="m", workspace_root="/workspace",
        database_url="sqlite+aiosqlite://", redis_url="redis://unused", jwt_secret="eval",
        token_ttl_secs=600, sandbox_local_simulation=False,
        open_sandbox_domain="localhost:8080", sandbox_image="python:3.13-slim",
    )
    async with open_agent(tmp_path, settings):
        pass
    assert created["image"] == "python:3.13-slim"
    assert "network_policy" not in created["kwargs"]
    fake_sandbox.destroy.assert_awaited_once()


# GAIA 只把问题与本题附件交给 Agent，按 FINAL ANSWER 提取答案，拒绝路径越界。
def test_gaia(tmp_path):
    from evals.benchmarks.gaia import answer, attachment

    assert answer("calculation\nFINAL ANSWER: 42\n") == "42"
    assert answer("Paris") == "Paris"
    path = tmp_path / "file.pdf"
    path.write_bytes(b"pdf")
    assert attachment(tmp_path, "file.pdf") == path
    for name in ("../data", "metadata.parquet", "/etc/passwd", "missing.pdf"):
        with pytest.raises(ValueError):
            attachment(tmp_path, name)


# τ³ 批量调用保持一次官方 assistant 动作，按 call_id 回填，不转成下一条用户消息。
async def test_tau_batch(tmp_path):
    from evals.agent import open_agent
    from evals.benchmarks.tau3 import ProxyTools
    from server.settings import load_settings

    calls = []

    async def exchange(batch):
        calls.append(batch)
        return [{"id": t["id"], "content": "order-" + t["id"], "error": False} for t in reversed(batch)]

    class Model:
        async def stream(self, messages, tools):
            assert len(tools) == 1
            if messages[-1]["role"] == "user":
                yield ToolCallDelta(0, "a", "lookup", "{}")
                yield ToolCallDelta(1, "b", "lookup", "{}")
                yield Finish("tool_calls")
            else:
                assert [m["content"] for m in messages[-2:]] == ["order-a", "order-b"]
                yield TextDelta("ok")
                yield Finish("stop")

    proxy = ProxyTools([{"name": "lookup", "description": "get", "parameters": {"type": "object"}}], exchange)
    async with open_agent(tmp_path, load_settings(), llm=Model(), registry=proxy) as agent:
        result = await agent.run("go")
        assert result.output == "ok" and len(agent.turns) == 1
        assert [[t["id"] for t in batch] for batch in calls] == [["a", "b"]]


# 索引同步只按稳定 ID 增改选中项，重复执行不写，不能误删未选中项。
def test_index_sync():
    from evals.opik_reporter import sync_index

    dataset = Mock()
    a, b = business_cases()[:2]
    rows = [{"id": "original", **a.index}, {"id": "other", **b.index}]
    dataset.get_version_info.return_value = SimpleNamespace(id="version", version_name="v1")
    dataset.get_version_view.return_value.get_items.return_value = rows
    dataset.get_items.return_value = rows
    assert sync_index(dataset, [a]) == ("version", {a.id: "original"})
    dataset.insert.assert_not_called()
    dataset.update.assert_not_called()
    dataset.get_items.return_value = [{**rows[0], "case_revision": "old"}, rows[1]]
    sync_index(dataset, [a])
    dataset.update.assert_called_once_with([rows[0]])
    dataset.delete.assert_not_called()
    dataset.get_items.return_value = [rows[0], rows[0]]
    with pytest.raises(ValueError):
        sync_index(dataset, [a])


# 异常、事件、资源和自定义 span 名称都不能把题目正文带到 OTLP。
def test_sanitized_trace():
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import StatusCode
    from evals.opik_reporter import sanitize

    provider = TracerProvider(resource=Resource({"host": "secret"}))
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with provider.get_tracer("agent.runtime").start_as_current_span("secret") as span:
        span.set_attribute("input", "secret")
        span.set_attribute("opik.metadata.app.run_id", "rid")
        span.record_exception(ValueError("secret"))
        span.set_status(StatusCode.ERROR, "secret")
    clean = sanitize(exporter.get_finished_spans()[0], project="custom-eval")
    assert clean.attributes["opik.metadata.app.run_id"] == "rid"
    assert clean.resource.attributes["opik.project_name"] == "custom-eval"
    assert clean.status.status_code == StatusCode.ERROR
    assert "secret" not in clean.to_json()
    provider.shutdown()


# 显式开启 EVAL_CAPTURE_CONTENT 时，采集层与 sanitize 同步放行 chat 与工具正文，但仍过滤未知属性和资源字段。
async def test_capture_content_opt_in(tmp_path, monkeypatch):
    import opik
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import StatusCode
    from evals import opik_reporter
    from evals.agent import open_agent
    from server.settings import load_settings

    # 1. sanitize 在 capture_content=True 时放行正文与错误描述，仍丢弃未知属性和资源字段。
    provider = TracerProvider(resource=Resource({"host": "secret-host"}))
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    with provider.get_tracer("agent.llm").start_as_current_span("chat") as span:
        span.set_attribute("gen_ai.operation.name", "chat")
        span.set_attribute("input", '{"messages":[{"role":"user","content":"hi"}]}')
        span.set_attribute("output", '{"messages":[{"role":"assistant","content":"hello"}]}')
        span.set_attribute("gen_ai.tool.call.arguments", '{"q":"x"}')
        span.set_attribute("gen_ai.tool.call.result", '{"ok":true}')
        span.set_attribute("unknown.secret", "drop-me")
        span.set_status(StatusCode.ERROR, "fetch timeout")
    raw = exporter.get_finished_spans()[0]
    with_content = opik_reporter.sanitize(raw, capture_content=True)
    assert with_content.attributes["input"].endswith('"hi"}]}')
    assert with_content.attributes["output"].endswith('"hello"}]}')
    assert with_content.attributes["gen_ai.tool.call.arguments"] == '{"q":"x"}'
    assert with_content.attributes["gen_ai.tool.call.result"] == '{"ok":true}'
    assert "unknown.secret" not in with_content.attributes
    assert "secret-host" not in with_content.to_json()
    assert with_content.status.description == "fetch timeout"
    provider.shutdown()

    # 2. Reporter 默认关闭，EVAL_CAPTURE_CONTENT=true 时开启。
    monkeypatch.setattr(opik, "Opik", Mock())
    monkeypatch.setattr(opik_reporter, "OTLPSpanExporter", Mock())
    monkeypatch.delenv("EVAL_CAPTURE_CONTENT", raising=False)
    assert opik_reporter.Reporter().capture_content is False
    monkeypatch.setenv("EVAL_CAPTURE_CONTENT", "true")
    assert opik_reporter.Reporter().capture_content is True

    # 3. open_agent 随 EVAL_CAPTURE_CONTENT 切换 Span 的 input/output 记录。
    class Model:
        async def stream(self, messages, tools):
            yield TextDelta("pong")
            yield Finish("stop", 4)

    monkeypatch.delenv("EVAL_CAPTURE_CONTENT", raising=False)
    async with open_agent(tmp_path, load_settings(), llm=Model()) as agent:
        await agent.run("ping")
        root = next(s for s in agent.memory.get_finished_spans() if s.name == "invoke_agent")
        assert "input" not in root.attributes and "output" not in root.attributes

    monkeypatch.setenv("EVAL_CAPTURE_CONTENT", "true")
    async with open_agent(tmp_path, load_settings(), llm=Model()) as agent:
        await agent.run("ping")
        root = next(s for s in agent.memory.get_finished_spans() if s.name == "invoke_agent")
        assert "ping" in root.attributes["input"] and "pong" in root.attributes["output"]


# OTel 延迟可等待，零/多条命中或 Thread 不一致都不可绑到实验项。
def test_trace_lookup():
    from evals.opik_reporter import find_trace

    client = Mock()
    trace = SimpleNamespace(id="uuid", thread_id="s")
    client.search_traces.return_value = [trace]
    assert find_trace(client, "s", "run", project="custom-eval") == "uuid"
    assert client.search_traces.call_args.kwargs["project_name"] == "custom-eval"
    assert """$["app.run_id"]""" in client.search_traces.call_args.kwargs["filter_string"]
    for hits in ([], [trace, trace], [SimpleNamespace(id="x", thread_id="other")]):
        client.search_traces.return_value = hits
        with pytest.raises(ValueError):
            find_trace(client, "s", "run", project="custom-eval")


# 按项目隔离获取 Dataset：先在目标项目创建，409 才按项目读取并拒绝跨项目回退。
def test_project_dataset_isolation():
    from evals.opik_reporter import get_or_create_project_dataset

    class Conflict(Exception):
        status_code = 409

    client = Mock()
    created = SimpleNamespace(id="ds-new", project_name="proj-a")
    client.create_dataset.return_value = created
    assert get_or_create_project_dataset(client, "agent-regression", "proj-a") is created
    client.create_dataset.assert_called_once_with(name="agent-regression", project_name="proj-a")
    client.get_dataset.assert_not_called()

    # 同项目已存在（409）时回退读取并校验归属项目一致。
    existing = SimpleNamespace(id="ds-old", project_name="proj-a")
    client.create_dataset.side_effect = Conflict()
    client.get_dataset.return_value = existing
    assert get_or_create_project_dataset(client, "agent-regression", "proj-a") is existing
    client.get_dataset.assert_called_once_with(name="agent-regression", project_name="proj-a")

    # 服务端跨项目返回其他项目的同名 Dataset 时必须拒绝。
    client.get_dataset.return_value = SimpleNamespace(id="ds-other", project_name="proj-b")
    with pytest.raises(ValueError, match="proj-b"):
        get_or_create_project_dataset(client, "agent-regression", "proj-a")


# OPIK_PROJECT_NAME 可配置并同步作用于 SDK 客户端与 OTLP 导出头；缺省回退默认评测项目。
def test_opik_project_config(monkeypatch):
    import opik
    from evals import opik_reporter

    fake_client = Mock()
    fake_exporter = Mock()
    monkeypatch.setattr(opik, "Opik", Mock(return_value=fake_client))
    exporter_cls = Mock(return_value=fake_exporter)
    monkeypatch.setattr(opik_reporter, "OTLPSpanExporter", exporter_cls)

    monkeypatch.setenv("OPIK_PROJECT_NAME", "my-eval-proj")
    reporter = opik_reporter.Reporter()
    assert reporter.project == "my-eval-proj"
    assert opik.Opik.call_args.kwargs["project_name"] == "my-eval-proj"
    assert exporter_cls.call_args.kwargs["headers"]["projectName"] == "my-eval-proj"

    monkeypatch.setenv("OPIK_PROJECT_NAME", "  ")
    default_reporter = opik_reporter.Reporter()
    assert default_reporter.project == opik_reporter.PROJECT


# 任务运行失败不在 pytest 的异常链或本地结果中回显题目；显式要求上报时丢分必须失败。
async def test_result_failure(tmp_path, monkeypatch):
    from evals import test_evals

    async def broken(*args):
        raise RuntimeError("secret")

    monkeypatch.setattr(test_evals, "execute", broken)
    config = SimpleNamespace(option=SimpleNamespace(profile="smoke"), eval_directory=tmp_path, eval_records=[])
    with pytest.raises(pytest.fail.Exception) as exc:
        await test_evals.test_case(business_cases()[0], tmp_path, (None, None, None), config)
    assert exc.value.__context__ is None
    assert config.eval_records[0]["outcome"] == "error"
    assert "secret" not in (tmp_path / "results.jsonl").read_text()


# start 必须在首次读取实验前把状态置为 running，避免 Opik 默认 completed 在长评测中途提前触发聚合表。
def test_start_marks_experiment_running_before_read(monkeypatch):
    from evals import opik_reporter

    calls = []
    exp = Mock(id="exp-1")
    exp.experiments_rest_client.update_experiment.side_effect = lambda eid, **kw: calls.append(("update", eid, kw))
    exp.get_experiment_data.side_effect = lambda: (calls.append(("get_data",)), SimpleNamespace(project_id="proj-1"))[1]

    reporter = object.__new__(opik_reporter.Reporter)
    reporter.client = Mock()
    reporter.client.create_experiment.return_value = exp
    reporter.host = "http://localhost:5293/api"
    reporter.workspace = "default"
    reporter.project = "lordmoon-agent-eval"
    reporter.experiments = {}

    monkeypatch.setattr(opik_reporter, "get_or_create_project_dataset", Mock(return_value=SimpleNamespace(id="ds-1")))
    monkeypatch.setattr(opik_reporter, "sync_index", Mock(return_value=("ver-1", {"c1": "item-1"})))

    url = reporter.start("gaia", [], {"profile": "smoke"}, "run-1")
    assert "/projects/proj-1/experiments/" in url
    assert calls == [("update", "exp-1", {"status": "running"}), ("get_data",)]


# 即使 SDK flush 成功，回读缺分、重复 Trace 或 Item 关联错误都不能静默通过；校验通过标 completed，失败标 failed。
def test_verify_experiment(monkeypatch):
    from evals import opik_reporter

    reporter = object.__new__(opik_reporter.Reporter)
    reporter.client = Mock()
    reporter.exporter = Mock()
    exp = Mock(id="exp-1")
    reporter.experiments = {"gaia": (exp, {})}
    reporter.expected = {"gaia": {"t": ("i", {"eval.accuracy": 1})}}
    item = SimpleNamespace(trace_id="t", dataset_item_id="i", feedback_scores=[{"name": "eval.accuracy", "value": 1}])
    exp.get_items.return_value = [item]
    reporter.verify()
    exp.experiments_rest_client.update_experiment.assert_called_once_with("exp-1", status="completed")

    monkeypatch.setattr(opik_reporter, "time", SimpleNamespace(monotonic=Mock(side_effect=[0, 21, 0, 21])))
    for bad in ([item, item], [SimpleNamespace(trace_id="t", dataset_item_id="i", feedback_scores=[])]):
        exp.experiments_rest_client.update_experiment.reset_mock()
        exp.get_items.return_value = bad
        with pytest.raises(RuntimeError, match="readback"):
            reporter.verify()
        exp.experiments_rest_client.update_experiment.assert_called_once_with("exp-1", status="failed")


# 评测默认屏蔽 HuggingFace 公开基准镜像，并支持通过 EVAL_WEB_BLOCKED_URLS 追加去重规则。
def test_eval_settings_blocks_benchmark_mirrors_and_allows_extra(monkeypatch):
    from evals.agent import DEFAULT_WEB_BLOCKED_URLS, eval_settings

    monkeypatch.setenv("EVAL_API_KEY", "k")
    monkeypatch.setenv("EVAL_MODEL", "m")
    monkeypatch.setenv("EVAL_SANDBOX_DOMAIN", "localhost:8080")
    monkeypatch.delenv("EVAL_WEB_BLOCKED_URLS", raising=False)
    default = eval_settings()
    assert default.web_blocked_urls == DEFAULT_WEB_BLOCKED_URLS

    monkeypatch.setenv("EVAL_WEB_BLOCKED_URLS", " mirror.example.com/gaia , huggingface.co/datasets , ")
    custom = eval_settings()
    assert custom.web_blocked_urls == (*DEFAULT_WEB_BLOCKED_URLS, "mirror.example.com/gaia")


# 导入后端应用与 A2A 客户端时，默认禁用 a2a-sdk 旧版埋点，不产生 DeprecationWarning。
def test_a2a_import_no_legacy_tracing_warning():
    import subprocess
    import sys

    env = {k: v for k, v in os.environ.items() if k != "OTEL_INSTRUMENTATION_A2A_SDK_ENABLED"}
    res = subprocess.run(
        [sys.executable, "-W", "error::DeprecationWarning", "-c", "import server.api.app"],
        env=env, capture_output=True, text=True, check=False,
    )
    assert res.returncode == 0, res.stderr


# Run 失败（如撞穿 max_turns）仍保留内存真实 Trace、导出到 Opik 并附带 error_info 与失败原因；脱敏模式不泄正文。
async def test_failed_run_reports_real_trace_and_reason(tmp_path, monkeypatch):
    from opentelemetry.sdk.trace.export import SpanExportResult
    from evals import opik_reporter, test_evals
    from evals.agent import open_agent
    from server.agent import loop as agent_loop_mod
    from server.agent import runner as runner_mod
    from server.settings import load_settings

    # 压小主循环上限为 1 轮，持续请求工具以稳定触发 max_turns 熔断。
    orig_loop = agent_loop_mod.agent_loop
    monkeypatch.setattr(runner_mod, "agent_loop", lambda *a, **kw: orig_loop(*a, max_turns=1, **kw))

    class LoopModel:
        async def stream(self, messages, tools):
            yield ToolCallDelta(0, "c1", "read", '{"path":"README.md"}')
            yield Finish("tool_calls", 10)

    case = next(c for c in business_cases() if c.id == "workspace.read-only")
    orig_open = test_evals.open_agent
    monkeypatch.setattr(test_evals, "open_agent", lambda p, s, **kw: orig_open(p, s, llm=LoopModel(), **kw))

    reporter = object.__new__(opik_reporter.Reporter)
    reporter.project = "eval-proj"
    reporter.capture_content = False
    reporter.client = Mock()
    reporter.client.search_traces.return_value = []
    reporter.exporter = Mock()
    reporter.exporter.export.return_value = SpanExportResult.SUCCESS
    exp = Mock(id="exp-1")
    reporter.experiments = {"regression": (exp, {case.id: "item-1"})}
    reporter.expected = {"regression": {}}

    def fake_search(**kw):
        rid = kw["filter_string"].split('"')[3]
        return [SimpleNamespace(id="trace-1", thread_id=captured_sid[0])]

    captured_sid = []
    orig_export = reporter._export_agent_trace

    def spy_export(agent):
        captured_sid.append(agent.session_id)
        return orig_export(agent)

    reporter._export_agent_trace = spy_export
    reporter.client.search_traces.side_effect = fake_search

    config = SimpleNamespace(option=SimpleNamespace(profile="smoke"), eval_directory=tmp_path, eval_records=[])
    with pytest.raises(pytest.fail.Exception) as exc:
        await test_evals.test_case(case, tmp_path, (load_settings(), "m", reporter), config)
    assert exc.value.__context__ is None
    assert "run_failed:max_turns_exceeded" in str(exc.value)
    assert config.eval_records[0]["outcome"] == "error"
    assert config.eval_records[0]["error"] == "run_failed:max_turns_exceeded"
    assert config.eval_records[0]["session_id"] == captured_sid[0]

    # OTLP 导出的 root span 保留 error.type，且通过 REST update_trace 与 eval.error 上报原因并关联实验项。
    exported_spans = reporter.exporter.export.call_args.args[0]
    root = next(s for s in exported_spans if s.name == "invoke_agent")
    assert root.attributes["error.type"] == "max_turns_exceeded"
    update_kw = reporter.client.rest_client.traces.update_trace.call_args.kwargs
    assert update_kw["error_info"].exception_type == "run_failed:max_turns_exceeded"
    scores_arg = reporter.client.log_traces_feedback_scores.call_args.args[0]
    err_score = next(s for s in scores_arg if s["name"] == "eval.error")
    assert err_score["value"] == 1.0 and err_score["reason"] == "run_failed:max_turns_exceeded"
    exp.insert.assert_called_once()


# Run 启动前即异常时，仍创建兜底 eval.error Trace 关联实验项；脱敏模式不泄异常正文，开启 capture_content 才带详情。
async def test_pre_run_error_reports_fallback_trace_and_reason(tmp_path, monkeypatch):
    from evals import opik_reporter, test_evals

    async def broken(*args):
        raise RuntimeError("secret-boom")

    monkeypatch.setattr(test_evals, "execute", broken)
    case = business_cases()[0]

    for capture, expect_secret in ((False, False), (True, True)):
        reporter = object.__new__(opik_reporter.Reporter)
        reporter.project = "eval-proj"
        reporter.capture_content = capture
        reporter.client = Mock()
        reporter.client.trace.return_value = SimpleNamespace(id=f"fallback-{capture}")
        exp = Mock(id="exp-1")
        reporter.experiments = {"regression": (exp, {case.id: "item-1"})}
        reporter.expected = {"regression": {}}

        out_dir = tmp_path / f"cap_{capture}"
        out_dir.mkdir()
        config = SimpleNamespace(option=SimpleNamespace(profile="smoke"), eval_directory=out_dir, eval_records=[])
        with pytest.raises(pytest.fail.Exception) as exc:
            await test_evals.test_case(case, out_dir, (None, None, reporter), config)
        assert exc.value.__context__ is None
        assert "secret-boom" not in (out_dir / "results.jsonl").read_text()

        trace_kw = reporter.client.trace.call_args.kwargs
        assert trace_kw["name"] == "eval.error"
        assert trace_kw["error_info"]["exception_type"] == "execute:RuntimeError"
        assert ("secret-boom" in trace_kw["error_info"]["message"]) is expect_secret
        scores_arg = reporter.client.log_traces_feedback_scores.call_args.args[0]
        err_score = next(s for s in scores_arg if s["name"] == "eval.error")
        assert err_score["value"] == 1.0
        assert ("secret-boom" in err_score["reason"]) is expect_secret
        exp.insert.assert_called_once()


# 计划运行 6 条但实际只上报 3 条时，verify 必须拒绝并将实验标为 failed 而非 completed。
def test_verify_experiment_rejects_missing_planned_trials():
    from evals import opik_reporter

    reporter = object.__new__(opik_reporter.Reporter)
    reporter.client = Mock()
    reporter.exporter = Mock()
    exp = Mock(id="exp-1")
    reporter.experiments = {"gaia": (exp, {})}
    reporter.planned = {"gaia": 6}
    reporter.expected = {"gaia": {"t1": ("i1", {"eval.accuracy": 1.0})}}

    with pytest.raises(RuntimeError, match="expected 6 trials, recorded 1"):
        reporter.verify()
    exp.experiments_rest_client.update_experiment.assert_called_once_with("exp-1", status="failed")


# 终端汇总输出独立标题、pytest 与评测结果的区分说明、pass/fail/error 与 scored 计数及失败明细。
def test_terminal_summary_distinguishes_pytest_and_eval_outcomes(tmp_path):
    from evals import conftest

    lines = []
    sections = []
    terminal = SimpleNamespace(
        section=lambda title, **kw: sections.append(title),
        write_line=lines.append,
    )
    config = SimpleNamespace(
        eval_directory=tmp_path,
        eval_links=["http://localhost:5293/exp"],
        eval_records=[
            {"dataset": "gaia-2023-validation", "group": "1", "case_id": "c1", "trial": 1,
             "outcome": "pass", "scores": {"accuracy": 1.0}},
            {"dataset": "gaia-2023-validation", "group": "2", "case_id": "c2", "trial": 1,
             "outcome": "fail", "scores": {"accuracy": 0.0}, "reason": "answer_mismatch"},
            {"dataset": "gaia-2023-validation", "group": "2", "case_id": "c3", "trial": 1,
             "outcome": "error", "scores": {}, "error": "run_failed:max_turns_exceeded"},
        ],
    )
    conftest.pytest_terminal_summary(terminal, config)
    output = "\n".join(lines)
    assert sections == ["Evaluation Summary (评测实际结果)"]
    assert "pytest PASSED/FAILED" in output
    assert "gaia-2023-validation: 1/3 pass, 1 fail, 1 error  scored=2/3  accuracy=0.500" in output
    assert "[fail] c2 trial=1 answer_mismatch" in output
    assert "[error] c3 trial=1 run_failed:max_turns_exceeded" in output


# 报错用例上报 Opik 时按题库补记主得分为 0（GAIA accuracy、τ³ reward、regression 检查项），避免聚合均分虚高且遵守脱敏开关。
def test_record_error_zeros_primary_scores():
    from evals import opik_reporter
    from evals.cases import Case

    cases = [
        (Case("gaia", "g1", "2"), {"eval.accuracy"}),
        (Case("tau3", "retail:1", "retail"), {"eval.reward"}),
        (
            Case("regression", "r1", data={"expect": {
                "required_tools": ["read"], "forbidden_tools": [], "output_contains": ["ok"], "workspace_unchanged": False,
            }}),
            {"eval.required_tools", "eval.output_contains"},
        ),
    ]
    for capture, expect_secret in ((False, False), (True, True)):
        for case, expected_zero_keys in cases:
            reporter = object.__new__(opik_reporter.Reporter)
            reporter.project = "eval-proj"
            reporter.capture_content = capture
            reporter.client = Mock()
            reporter.client.trace.return_value = SimpleNamespace(id=f"t-{case.source}")
            exp = Mock(id="exp-1")
            reporter.experiments = {case.source: (exp, {case.id: "item-1"})}
            reporter.expected = {case.source: {}}

            reporter.record_error(case, "execute:TimeoutError", "secret-detail", 1234, total=500)
            payload = reporter.client.log_traces_feedback_scores.call_args.args[0]
            by_name = {s["name"]: s for s in payload}
            for key in expected_zero_keys:
                assert by_name[key]["value"] == 0.0
                assert ("secret-detail" in by_name[key]["reason"]) is expect_secret
            assert by_name["eval.error"]["value"] == 1.0
            assert by_name["eval.tokens"]["value"] == 500.0
            assert set(by_name) == expected_zero_keys | {"eval.error", "eval.duration_ms", "eval.tokens"}
            # verify() 回读预期也包含补零后的主得分。
            _, expected_scores = reporter.expected[case.source][f"t-{case.source}"]
            for key in expected_zero_keys:
                assert expected_scores[key] == 0.0


# Run 中途超时取消时，最后一轮未完成的 chat span 无用量不影响汇总前面已完成轮次的 eval.tokens 与本地 total_tokens；全无用量时仍返回 None。
async def test_timeout_preserves_completed_chat_span_tokens(tmp_path, monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager
    from opentelemetry.sdk.trace.export import SpanExportResult
    from evals import opik_reporter, test_evals
    from server.settings import load_settings
    from server.telemetry import trace_llm_stream

    second_turn = asyncio.Event()

    class HangingModel:
        calls = 0

        async def stream(self, messages, tools):
            self.calls += 1
            call_no = self.calls

            async def _raw():
                if call_no == 1:
                    yield ToolCallDelta(0, "c1", "read", '{"path":"README.md"}')
                    yield Finish("tool_calls", total_tokens=120)
                else:
                    second_turn.set()
                    await asyncio.Event().wait()

            async for ev in trace_llm_stream("m", "test", messages, tools, _raw()):
                yield ev

    orig_timeout = asyncio.timeout

    @asynccontextmanager
    async def expire_on_second_turn(secs):
        if secs != 600:
            async with orig_timeout(secs) as cm:
                yield cm
            return
        async with orig_timeout(10) as cm:
            async def expire():
                await second_turn.wait()
                cm.reschedule(asyncio.get_running_loop().time())

            watcher = asyncio.create_task(expire())
            try:
                yield cm
            finally:
                watcher.cancel()

    case = next(c for c in business_cases() if c.id == "workspace.read-only")
    orig_open = test_evals.open_agent
    monkeypatch.setattr(test_evals, "open_agent", lambda p, s, **kw: orig_open(p, s, llm=HangingModel(), **kw))
    monkeypatch.setattr(test_evals.asyncio, "timeout", expire_on_second_turn)

    reporter = object.__new__(opik_reporter.Reporter)
    reporter.project = "eval-proj"
    reporter.capture_content = False
    reporter.client = Mock()
    reporter.exporter = Mock()
    reporter.exporter.export.return_value = SpanExportResult.SUCCESS
    exp = Mock(id="exp-1")
    reporter.experiments = {"regression": (exp, {case.id: "item-1"})}
    reporter.expected = {"regression": {}}

    captured_agent = []
    orig_export = reporter._export_agent_trace

    def spy_export(agent):
        captured_agent.append(agent)
        return orig_export(agent)

    reporter._export_agent_trace = spy_export
    reporter.client.search_traces.side_effect = lambda **kw: [
        SimpleNamespace(id="trace-timeout", thread_id=captured_agent[0].session_id)
    ]

    config = SimpleNamespace(option=SimpleNamespace(profile="smoke"), eval_directory=tmp_path, eval_records=[])
    with pytest.raises(pytest.fail.Exception) as exc:
        await test_evals.test_case(case, tmp_path, (load_settings(), "m", reporter), config)
    assert exc.value.__context__ is None
    assert "execute:TimeoutError" in str(exc.value)

    # 确认确实有 2 个 chat span（第 1 个 120 tokens，第 2 个因取消无 total_tokens），仍汇总出 120。
    chat_spans = [
        s for s in captured_agent[0].memory.get_finished_spans()
        if s.attributes.get("gen_ai.operation.name") == "chat"
    ]
    assert [s.attributes.get("gen_ai.usage.total_tokens") for s in chat_spans] == [120, None]
    assert config.eval_records[0]["total_tokens"] == 120
    assert config.eval_records[0]["turns"][0]["total_tokens"] == 120

    scores_by_name = {
        s["name"]: s["value"] for s in reporter.client.log_traces_feedback_scores.call_args.args[0]
    }
    assert scores_by_name["eval.tokens"] == 120.0
    assert scores_by_name["eval.error"] == 1.0
    assert scores_by_name["eval.required_tools"] == 0.0

    # 所有 chat span 都缺用量时，_usage_tokens 仍返回 None。
    no_usage_agent = SimpleNamespace(
        memory=SimpleNamespace(get_finished_spans=lambda: [SimpleNamespace(attributes={"gen_ai.operation.name": "chat"})])
    )
    assert test_evals._usage_tokens(no_usage_agent) is None


