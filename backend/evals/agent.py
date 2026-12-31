"""按 trial 隔离真实 RunManager。OTel 先留在内存，只有显式上报才导出。"""

import asyncio
import hashlib
import os
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic

from fakeredis import FakeAsyncRedis
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from server.agent.events import ToolStartEvent
from server.agent.loop import is_max_turns_error
from server.api.app import create_app
from server.db import agents, messages, sessions, tasks, users
from server.llm.openai_client import OpenAIClient
from server.sandbox.manager import SandboxHandle, SandboxManager
from server.sandbox.workspace import LocalWorkspaceBackend, OpenSandboxBackend, SandboxWorkspace
from server.settings import Settings, TelemetryConfig
from server.tests.db_fixture import temporary_db
from server.tests.helpers import MemoryObjectStorage


DEFAULT_WEB_BLOCKED_URLS = (
    "datasets-server.huggingface.co",
    "huggingface.co/datasets",
)


def capture_content_enabled():
    return os.getenv("EVAL_CAPTURE_CONTENT", "").strip().lower() in ("1", "true", "yes", "on")


def eval_web_blocked_urls() -> tuple[str, ...]:
    extra = [item.strip() for item in os.getenv("EVAL_WEB_BLOCKED_URLS", "").split(",") if item.strip()]
    return tuple(dict.fromkeys((*DEFAULT_WEB_BLOCKED_URLS, *extra)))


def eval_settings(*, simulated_tools=False):
    # 不加载开发机 .env / config.toml，尤其不可复用生产存储、遥测端点。
    from server.settings import ModelConfig, ProviderConfig

    model_id = os.environ["EVAL_MODEL"]
    raw_modalities = [m.strip().lower() for m in os.getenv("EVAL_MODEL_INPUT_MODALITIES", "text").split(",") if m.strip()]
    modalities = tuple(dict.fromkeys(raw_modalities)) or ("text",)
    vision_model = os.getenv("EVAL_VISION_MODEL", "").strip()
    providers = {"eval": ProviderConfig("eval", os.environ["EVAL_API_KEY"], os.getenv("EVAL_BASE_URL") or None)}
    models = {model_id: ModelConfig(model_id, "eval", model_id, input_modalities=modalities)}
    if vision_model and vision_model not in models:
        models[vision_model] = ModelConfig(vision_model, "eval", vision_model, input_modalities=("text", "image"))
    return Settings(
        api_key=os.environ["EVAL_API_KEY"], base_url=os.getenv("EVAL_BASE_URL"),
        model=model_id, default_model=model_id, vision_model=vision_model,
        input_modalities=modalities, providers=providers, models=models,
        workspace_root="/workspace",
        database_url="sqlite+aiosqlite://", redis_url="redis://unused", jwt_secret="eval-only",
        token_ttl_secs=600, sandbox_local_simulation=simulated_tools,
        open_sandbox_domain=os.getenv("EVAL_SANDBOX_DOMAIN", ""),
        open_sandbox_api_key=os.getenv("EVAL_SANDBOX_API_KEY", ""),
        sandbox_image=os.getenv("EVAL_SANDBOX_IMAGE", "python:3.13-slim"),
        tavily_api_key=os.getenv("EVAL_TAVILY_API_KEY", ""),
        web_blocked_urls=eval_web_blocked_urls(),
    )


@asynccontextmanager
async def open_agent(tmp_path, settings, *, llm=None, registry=None, capture_content=None):
    async with AsyncExitStack() as stack:
        # pytest 默认保留最近几次 tmp_path，包含对话正文的临时库不能随之保留。
        tmp_path = Path(stack.enter_context(TemporaryDirectory(dir=tmp_path)))
        # τ³ 仅注册模拟环境工具，不执行本机命令；普通真实评测使用无宿主机挂载的临时容器。
        if registry is not None or (llm is not None and settings.sandbox_local_simulation):
            workspace = SandboxWorkspace(LocalWorkspaceBackend(tmp_path / "workspace"))
            if registry is not None:
                if llm is None:
                    llm = OpenAIClient(settings)
                    stack.push_async_callback(llm.aclose)
                registry.model = llm
                llm = registry
        else:
            if settings.sandbox_local_simulation or not settings.open_sandbox_domain:
                raise ValueError("OpenSandbox required: set EVAL_SANDBOX_DOMAIN")
            from opensandbox import Sandbox
            from opensandbox.config import ConnectionConfig

            config = ConnectionConfig(domain=settings.open_sandbox_domain, api_key=settings.open_sandbox_api_key or None)
            sandbox = await Sandbox.create(settings.sandbox_image, connection_config=config,
                                           timeout=timedelta(seconds=settings.sandbox_idle_timeout_seconds))
            stack.push_async_callback(sandbox.destroy)
            workspace = SandboxWorkspace(OpenSandboxBackend(sandbox))
            await workspace.create_dir(".")

        async def bind(session_id, host_path, provider_id, metadata):
            return SandboxHandle(session_id, session_id, host_path, workspace)

        factory = await stack.enter_async_context(temporary_db(tmp_path))
        redis = FakeAsyncRedis()
        stack.push_async_callback(redis.aclose)
        async with factory() as db:
            user = await users.create_user(db, "eval", "no-login")
            agent = await agents.create_agent(db, name="eval")

        provider = TracerProvider(resource=Resource({}), shutdown_on_exit=False)
        stack.callback(provider.shutdown)
        memory = InMemorySpanExporter()
        provider.add_span_processor(SimpleSpanProcessor(memory))
        capture = capture_content_enabled() if capture_content is None else capture_content
        settings = replace(settings, telemetry=TelemetryConfig(capture_content=capture), s3_access_key="",
                           local_mode_enabled=False)
        app = create_app(settings=settings, llm=llm, registry=registry, session_factory=factory,
                         redis_client=redis, storage=MemoryObjectStorage(),
                         sandbox_manager=SandboxManager(settings, sandbox_factory=bind),
                         tracer_provider=provider)
        await stack.enter_async_context(app.router.lifespan_context(app))
        yield EvalAgent(app.state, user.id, agent.id, workspace, memory)


@dataclass
class Turn:
    session_id: str
    run_id: str
    status: str
    output: str
    tool_calls: list[str]
    total_tokens: int | None
    duration_ms: int
    error: str | None = None


class RunFailedError(RuntimeError):
    """单次 Agent Run 未正常 completed（如超 max_turns、模型异常或取消）。"""

    def __init__(self, turn: Turn):
        self.turn = turn
        self.code = (
            "run_failed:max_turns_exceeded"
            if turn.status == "failed" and is_max_turns_error(turn.error)
            else f"run_{turn.status}"
        )
        self.detail = turn.error or f"Run {turn.run_id}: {turn.status}"
        super().__init__(self.detail)


class EvalAgent:
    def __init__(self, state, user_id, agent_id, workspace, memory):
        self.state, self.user_id, self.agent_id = state, user_id, agent_id
        self.workspace, self.memory = workspace, memory
        self.session_id = None
        self.turns: list[Turn] = []
        self.attempts = set()

    async def snapshot(self):
        return {p: hashlib.sha256(await self.workspace.read_bytes(p)).digest()
                for p in await self.workspace.list_files()}

    async def prepare(self, files):
        for path, text in files.items():
            await self.workspace.write_text(path, text)
        self.before = await self.snapshot()

    async def run(self, message):
        manager = self.state.run_manager
        started = monotonic()
        self.session_id, rid = await manager.start_run(self.user_id, self.agent_id, self.session_id, message)
        try:
            while True:
                calls = []
                async for _, event in manager.subscribe(rid):
                    if isinstance(event, ToolStartEvent):
                        calls.append(event.name)
                        self.attempts.add(event.name)
                async with self.state.session_factory() as db:
                    run = await sessions.get_run(db, rid)
                    rows = [m for m in await messages.list_session_messages(db, self.session_id)
                            if m.run_id == rid and m.role == "assistant"]
                tokens = [m.usage_tokens for m in rows if m.usage_tokens is not None]
                usage = sum(tokens) if tokens else None
                turn = Turn(self.session_id, rid, run.status, (rows[-1].content or "") if rows else "",
                            calls, usage, int((monotonic() - started) * 1000), error=run.error)
                self.turns.append(turn)
                if turn.status != "completed":
                    raise RunFailedError(turn)
                started = monotonic()
                # 后台工具可能在父 Run 结束后才投递结果或启动唤醒 Run。
                while True:
                    async with self.state.session_factory() as db:
                        pending = (any(t.status == "running" for t in await tasks.list_session_tasks(db, self.session_id))
                                   or await tasks.list_wakeup_eligible_tasks(db, self.session_id))
                        runs = await sessions.list_runs(db, self.session_id)
                    next_run = next((r for r in runs if r.seq > run.seq), None)
                    if next_run:
                        rid = next_run.id
                        break
                    if not pending:
                        return turn
                    await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            await asyncio.wait_for(manager.cancel(self.user_id, rid), 10)
            status, error, usage = "cancelled", None, None
            try:
                async with self.state.session_factory() as db:
                    run = await sessions.get_run(db, rid)
                    rows = [m for m in await messages.list_session_messages(db, self.session_id)
                            if m.run_id == rid and m.role == "assistant" and m.usage_tokens is not None]
                if run is not None:
                    status, error = run.status, run.error
                if rows:
                    usage = sum(m.usage_tokens for m in rows)
            except Exception:
                pass
            self.turns.append(Turn(self.session_id, rid, status, "", calls, usage,
                                   int((monotonic() - started) * 1000), error=error))
            raise

    async def check(self, expect):
        spans = self.memory.get_finished_spans()
        if not any(s.name == "invoke_agent" for s in spans):
            raise RuntimeError("missing run evidence")
        tools = [s for s in spans if s.attributes.get("gen_ai.operation.name") == "execute_tool"]
        attempted = self.attempts | {s.attributes["gen_ai.tool.name"] for s in tools}
        succeeded = {s.attributes["gen_ai.tool.name"] for s in tools if s.status.status_code != StatusCode.ERROR}
        checks = {}
        if expect["required_tools"]:
            checks["required_tools"] = succeeded.issuperset(expect["required_tools"])
        if expect["forbidden_tools"]:
            checks["forbidden_tools"] = attempted.isdisjoint(expect["forbidden_tools"])
        if expect["output_contains"]:
            checks["output_contains"] = all(s in self.turns[-1].output for s in expect["output_contains"])
        if expect["workspace_unchanged"]:
            checks["workspace_unchanged"] = self.before == await self.snapshot()
        return checks
