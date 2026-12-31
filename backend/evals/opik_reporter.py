"""只上传案例索引、数值指标及脱敏后的现有 Span；没有第二条 SDK Task Trace。"""

import math
import os
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone

from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Event, ReadableSpan
from opentelemetry.sdk.trace.export import SpanExportResult
from opentelemetry.trace import Status

from evals.agent import capture_content_enabled
from evals.cases import DATASETS
from server.settings import TelemetryConfig
from server.telemetry import build_otlp_headers

PROJECT = "lordmoon-agent-eval"
ATTRS = {
    "thread_id", "opik.metadata.app.run_id", "opik.metadata.app.status", "opik.metadata.app.trigger",
    "gen_ai.conversation.id", "gen_ai.conversation.compacted", "gen_ai.operation.name",
    "gen_ai.tool.name", "gen_ai.request.model", "gen_ai.provider.name",
    "gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens", "gen_ai.usage.total_tokens",
    "gen_ai.usage.cache_read.input_tokens", "gen_ai.usage.reasoning.output_tokens",
    "gen_ai.response.time_to_first_chunk", "opik.metadata.app.tool.backgrounded",
    "error.type",
}
CONTENT_ATTRS = {"input", "output", "gen_ai.tool.call.arguments", "gen_ai.tool.call.result"}


def sanitize(span, project=PROJECT, *, capture_content=False):
    allowed = ATTRS | CONTENT_ATTRS if capture_content else ATTRS
    attrs = {k: v for k, v in span.attributes.items() if k in allowed}
    name = attrs.get("gen_ai.operation.name", "agent")
    if name == "execute_tool":
        name += " " + attrs["gen_ai.tool.name"]
    elif span.name in ("agent.compaction", "invoke_agent.subagent"):
        name = span.name
    events = [Event(e.name, {k: v for k, v in e.attributes.items()
                             if k in ("gen_ai.evaluation.name", "gen_ai.evaluation.score.value")}, e.timestamp)
              for e in span.events if e.name == "gen_ai.evaluation.result"]
    status = span.status if capture_content else Status(span.status.status_code)
    return ReadableSpan(name, context=span.context, parent=span.parent, kind=span.kind,
                        resource=Resource({"service.name": "agent-eval", "opik.project_name": project}),
                        attributes=attrs, events=events, status=status,
                        start_time=span.start_time, end_time=span.end_time,
                        instrumentation_scope=span.instrumentation_scope)


def _by_id(rows):
    by_id = {r["case_id"]: r for r in rows}
    if len(rows) != len(by_id):
        raise ValueError("duplicate case_id in Opik")
    return by_id


def get_or_create_project_dataset(client, name, project):
    # Opik 2.x 的 get_dataset 在目标项目无同名集时会回退到全 workspace 查找；
    # 先在目标项目创建，仅遇 409 已存在时再读取并核验归属项目，避免跨项目串用。
    try:
        return client.create_dataset(name=name, project_name=project)
    except Exception as exc:
        if getattr(exc, "status_code", None) != 409:
            raise
    dataset = client.get_dataset(name=name, project_name=project)
    if dataset.project_name != project:
        raise ValueError(f"dataset {name!r} belongs to project {dataset.project_name!r}, expected {project!r}")
    return dataset


def sync_index(dataset, cases):
    old = _by_id(dataset.get_items())
    additions, changes = [], []
    for case in cases:
        row = old.get(case.id)
        if not row:
            additions.append(case.index)
        elif any(row.get(k) != v for k, v in case.index.items()):
            changes.append(dict(case.index, id=row["id"]))
    if additions:
        dataset.insert(additions)
    if changes:
        dataset.update(changes)
    version = dataset.get_version_info()
    rows = _by_id(dataset.get_version_view(version.version_name).get_items())
    if dataset.get_version_info().id != version.id or any(
        rows.get(c.id, {}).get(k) != v for c in cases for k, v in c.index.items()
    ):
        raise ValueError("Opik dataset changed during sync")
    return version.id, {c.id: rows[c.id]["id"] for c in cases}


def find_trace(client, session_id, run_id, project=PROJECT):
    hits = client.search_traces(project_name=project, max_results=2, wait_for_at_least=1,
                                wait_for_timeout=20, exclude=["input", "output"],
                                filter_string=f"""metadata.'$["app.run_id"]' = "{run_id}" """)
    if len(hits) != 1 or hits[0].thread_id != session_id:
        raise ValueError(f"expected one trace for run {run_id}")
    return hits[0].id


def _has_run_trace(agent):
    return bool(
        agent is not None
        and agent.session_id
        and agent.turns
        and any(s.name == "invoke_agent" for s in agent.memory.get_finished_spans())
    )


def _error_scores(case):
    if case.source == "gaia":
        return {"accuracy": 0.0}
    if case.source == "tau3":
        return {"reward": 0.0}
    expect = case.data.get("expect") or {}
    return {k: 0.0 for k, v in expect.items() if v}


class Reporter:
    def __init__(self, project=None, *, capture_content=None):
        os.environ["OPIK_USAGE_REPORT_ENABLED"] = "false"
        from opik import Opik

        self.host = os.getenv("OPIK_URL_OVERRIDE", "http://localhost:5293/api").rstrip("/")
        self.workspace = (os.getenv("OPIK_WORKSPACE") or "default").strip() or "default"
        self.project = (project or os.getenv("OPIK_PROJECT_NAME") or PROJECT).strip() or PROJECT
        self.capture_content = capture_content_enabled() if capture_content is None else capture_content
        cfg = TelemetryConfig(project_name=self.project, workspace=self.workspace, api_key=os.getenv("OPIK_API_KEY", ""))
        self.client = Opik(project_name=self.project, host=self.host, workspace=self.workspace, api_key=cfg.api_key or None)
        self.exporter = OTLPSpanExporter(endpoint=self.host + "/v1/private/otel/v1/traces",
                                         headers=build_otlp_headers(cfg), timeout=10)
        self.experiments = {}
        self.expected = defaultdict(dict)
        self.planned = {}

    def start(self, source, cases, plan, run):
        from opik.url_helpers import get_experiment_url_by_id

        name = DATASETS[source]
        dataset = get_or_create_project_dataset(self.client, name, self.project)
        version, ids = sync_index(dataset, cases)
        experiment = self.client.create_experiment(
            dataset_name=name, dataset_version_id=version, project_name=self.project,
            name=f"{source}-{plan['profile']}-{run}", experiment_config=plan,
        )
        # SDK 2.5.7 的 create_experiment 未暴露 status，服务端默认标为 completed，会导致长评测中途提前触发聚合表。
        experiment.experiments_rest_client.update_experiment(experiment.id, status="running")
        self.experiments[source] = experiment, ids
        planned = getattr(self, "planned", None)
        if planned is None:
            planned = self.planned = {}
        if "count" in plan and "trials" in plan:
            planned[source] = plan["count"] * plan["trials"]
        url = get_experiment_url_by_id(dataset.id, experiment.id, self.host, self.workspace)
        # SDK 2.5.7 仍生成旧的 workspace 路径；2.x 对比页在项目下。
        project = experiment.get_experiment_data().project_id
        return url.replace("/experiments/", f"/projects/{project}/experiments/", 1)

    def _error_info(self, code, detail):
        text = (detail or code)[:1000] if self.capture_content else code
        return {"exception_type": code, "message": text, "traceback": text}

    def _export_agent_trace(self, agent):
        spans = sorted(agent.memory.get_finished_spans(), key=lambda s: s.start_time)
        for i in range(0, len(spans), 128):
            batch = [sanitize(s, self.project, capture_content=self.capture_content) for s in spans[i:i+128]]
            if self.exporter.export(batch) != SpanExportResult.SUCCESS:
                raise RuntimeError("OTLP export failed")
        return find_trace(self.client, agent.session_id, agent.turns[-1].run_id, self.project)

    def _log_item(self, case, tid, metrics, *, reasons=None):
        from opik.api_objects.experiment.experiment_item import ExperimentItemReferences

        experiment, ids = self.experiments[case.source]
        expected = self.expected[case.source]
        if tid in expected:
            raise ValueError("duplicate trace")
        scores = {f"eval.{k}": float(v) for k, v in metrics.items()}
        expected[tid] = ids[case.id], scores
        reasons = reasons or {}
        payload = [
            {"id": tid, "name": k, "value": v, **({"reason": reasons[k]} if k in reasons else {})}
            for k, v in scores.items()
        ]
        self.client.log_traces_feedback_scores(payload, project_name=self.project)
        experiment.insert([ExperimentItemReferences(dataset_item_id=ids[case.id], trace_id=tid, project_name=self.project)])

    def record(self, case, agent, scores, duration, total, *, reason=None):
        tid = self._export_agent_trace(agent)
        metrics = {**scores, "error": 0.0, "duration_ms": duration}
        if total is not None:
            metrics["tokens"] = total
        reasons = {f"eval.{k}": reason for k, v in scores.items() if not v} if reason else None
        self._log_item(case, tid, metrics, reasons=reasons)

    def record_error(self, case, error_code, error_detail, duration, *, agent=None, total=None):
        from opik.rest_api.types.error_info import ErrorInfo

        info = self._error_info(error_code, error_detail)
        if _has_run_trace(agent):
            tid = self._export_agent_trace(agent)
            self.client.rest_client.traces.update_trace(
                tid, project_name=self.project, error_info=ErrorInfo(**info),
            )
        else:
            now = datetime.now(timezone.utc)
            trace = self.client.trace(
                name="eval.error",
                project_name=self.project,
                start_time=now - timedelta(milliseconds=max(duration, 0)),
                end_time=now,
                metadata={"eval.case_id": case.id, "eval.error_code": error_code},
                error_info=info,
            )
            tid = trace.id
        zero = _error_scores(case)
        metrics = {**zero, "error": 1.0, "duration_ms": duration}
        if total is not None:
            metrics["tokens"] = total
        reasons = {f"eval.{k}": info["message"] for k in (*zero, "error")}
        self._log_item(case, tid, metrics, reasons=reasons)

    def verify(self):
        completed = set()
        try:
            self.exporter.shutdown()
            if not self.client.flush(timeout=30):
                raise RuntimeError("Opik flush failed")
            for source, (experiment, _) in self.experiments.items():
                expected = self.expected[source]
                planned = getattr(self, "planned", {}).get(source)
                if planned is not None and len(expected) != planned:
                    raise RuntimeError(f"Opik {source}: expected {planned} trials, recorded {len(expected)}")
                deadline = time.monotonic() + 20
                while True:
                    items = experiment.get_items()
                    actual = {item.trace_id: item for item in items}
                    if len(items) == len(expected) and actual.keys() == expected.keys():
                        for tid, (case_id, scores) in expected.items():
                            values = {s["name"]: s["value"] for s in actual[tid].feedback_scores}
                            if actual[tid].dataset_item_id != case_id or not all(
                                math.isclose(values.get(k, math.nan), v, rel_tol=1e-5) for k, v in scores.items()
                            ):
                                break
                        else:
                            break
                    if time.monotonic() >= deadline:
                        raise RuntimeError(f"Opik {source}: item/trace/score readback mismatch")
                    time.sleep(1)
                experiment.experiments_rest_client.update_experiment(experiment.id, status="completed")
                completed.add(source)
        finally:
            for source, (experiment, _) in self.experiments.items():
                if source not in completed:
                    try:
                        experiment.experiments_rest_client.update_experiment(experiment.id, status="failed")
                    except Exception:
                        pass
