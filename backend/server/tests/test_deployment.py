"""部署入口、连接池、探针与应用资源的生命周期;不访问外部服务。"""

import asyncio
import importlib
import sys
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from sqlalchemy import event

from server.api.app import create_app
from server.db import agents
from server.db.base import init_db, make_engine, make_session_factory
from server.db.models import User
from server.settings import load_settings

entry = importlib.import_module("server.main")


def _client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


# 本地缺省只监听环回;容器显式设地址端口,并为无限 SSE 设置 HTTP 排空上限。
def test_server_bind_and_drain(monkeypatch, patch_config):
    run = Mock()
    monkeypatch.setattr(entry.uvicorn, "run", run)
    monkeypatch.setattr(entry, "create_app", Mock())
    monkeypatch.setattr(sys, "argv", ["server"])
    entry.main()
    assert run.call_args.kwargs["host"] == "127.0.0.1"
    assert run.call_args.kwargs["port"] == 8000
    patch_config({"server": {"host": "0.0.0.0", "port": 8080}})
    entry.main()
    assert run.call_args.kwargs["host"] == "0.0.0.0"
    assert run.call_args.kwargs["port"] == 8080
    assert 0 < run.call_args.kwargs["timeout_graceful_shutdown"] <= 10


# 单次初始化命令建缺表并 seed 后退出,不拉起 Web 进程。
def test_init_only(monkeypatch, tmp_path):
    url = f"sqlite+aiosqlite:///{tmp_path / 'init.db'}"
    monkeypatch.setenv("DATABASE_URL", url)
    monkeypatch.setattr(sys, "argv", ["server", "--init-only"])
    run = Mock()
    monkeypatch.setattr(entry.uvicorn, "run", run)
    entry.main()
    run.assert_not_called()

    async def verify():
        engine = make_engine(url)
        try:
            async with make_session_factory(engine)() as session:
                assert await agents.get_agent(session, agents.DEFAULT_AGENT_ID)
        finally:
            await engine.dispose()

    asyncio.run(verify())


# 初始化异常应向部署任务报错,临时 engine 仍须释放且不启动服务。
def test_init_error_releases_engine(monkeypatch):
    engine = AsyncMock()
    monkeypatch.setattr(sys, "argv", ["server"])
    monkeypatch.setattr(entry, "make_engine", lambda url, **kw: engine)
    monkeypatch.setattr(entry, "init_db", AsyncMock(side_effect=RuntimeError("init failed")))
    with pytest.raises(RuntimeError, match="init failed"):
        entry.main()
    engine.dispose.assert_awaited_once()


@pytest.mark.parametrize(("section", "key", "value"), [
    ("server", "port", 0), ("server", "port", 65536), ("server", "port", "bad"),
    ("database", "pool_size", 0), ("database", "max_overflow", -1), ("database", "pool_recycle", -1),
    ("database", "pool_pre_ping", "sometimes"),
])
# 非法端口和可能放开连接上限的配置要在启动时报出配置键名。
def test_invalid_deployment_settings(monkeypatch, patch_config, section, key, value):
    patch_config({section: {key: value}})
    monkeypatch.setenv("DATABASE_URL", "mysql+asyncmy://localhost/agent")
    with pytest.raises(ValueError, match=f"{section}\\.{key}"):
        load_settings()


# MySQL 默认检查失效连接,可覆盖四项参数;SQLite 内存库不接收 QueuePool 专属选项。
async def test_mysql_pool_settings_and_sqlite(patch_config):
    url = "mysql+asyncmy://localhost/agent"
    engine = make_engine(url, pool_options=load_settings().mysql_pool_options)
    assert engine.pool._pre_ping and engine.pool._recycle > 0
    await engine.dispose()
    patch_config({"database": {"pool_pre_ping": False, "pool_size": 7, "pool_recycle": 120, "max_overflow": 0}})
    engine = make_engine(url, pool_options=load_settings().mysql_pool_options)
    assert not engine.pool._pre_ping and engine.pool._recycle == 120
    assert engine.pool.size() == 7 and engine.pool._max_overflow == 0
    await engine.dispose()
    sqlite = make_engine("sqlite+aiosqlite://", pool_options=load_settings().mysql_pool_options)
    async with sqlite.connect() as conn:
        assert (await conn.exec_driver_sql("SELECT 1")).scalar() == 1
    await sqlite.dispose()


# 存活探针不依赖外部服务;就绪必须实际发 SQL、PING Redis,且不持有 DB 连接等待 Redis。
async def test_public_probes(session_factory):
    engine = session_factory.kw["bind"]
    statements = []
    event.listen(engine.sync_engine, "before_cursor_execute", lambda *args: statements.append(args[2]))

    async def ping():
        assert engine.pool.checkedout() == 0
        return True

    redis = AsyncMock()
    redis.ping.side_effect = ping
    app = create_app(session_factory=session_factory, redis_client=redis, llm=object())
    async with _client(app) as client:
        assert (await client.get("/healthz")).status_code == 200
        assert not statements
        redis.ping.assert_not_awaited()
        assert (await client.get("/readyz")).status_code == 200
        assert statements
        redis.ping.assert_awaited_once()


@pytest.mark.parametrize("commit", [True, False])
# 内存 SQLite 共享物理连接:就绪探针不得替业务回滚或提交尚未结束的写事务。
async def test_readiness_preserves_sqlite_transaction(commit):
    engine = make_engine("sqlite+aiosqlite://")
    try:
        await init_db(engine)
        factory = make_session_factory(engine)
        app = create_app(session_factory=factory, redis_client=AsyncMock(), llm=object())
        async with factory() as session, _client(app) as client:
            session.add(User(id="u", username="tester", password_hash="unused"))
            await session.flush()
            assert (await client.get("/readyz")).status_code == 200
            if commit:
                await session.commit()
            else:
                await session.rollback()
        async with factory() as reader:
            assert (await reader.get(User, "u") is not None) == commit
    finally:
        await engine.dispose()


@pytest.mark.parametrize("failure", ["db", "redis", "false", "slow-db", "slow-redis"])
# 任一依赖失败、返回否或卡住均有界返回 503,不泄露异常详情,且存活不受影响。
async def test_readiness_fails_closed(session_factory, failure, caplog):
    redis = AsyncMock()
    redis.ping.return_value = failure != "false"
    app = create_app(session_factory=session_factory, redis_client=redis, llm=object())
    release = asyncio.Event()

    async def fail(*args):
        if failure.startswith("slow"):
            try:
                await release.wait()
            finally:
                await release.wait()  # 驱动收到取消后收尾仍可能卡住
        raise RuntimeError("private-connection-string")

    if failure.endswith("db"):
        session = AsyncMock()
        session.__aenter__.return_value = session
        session.execute.side_effect = fail
        app.state.session_factory = lambda: session
    elif failure != "false":
        redis.ping.side_effect = fail
    async with _client(app) as client:
        try:
            async with asyncio.timeout(2):
                response = await client.get("/readyz")
        finally:
            release.set()
        assert response.status_code == 503
        assert response.headers["cache-control"] == "no-store"
        assert "private-connection-string" not in response.text + caplog.text
        assert (await client.get("/healthz")).status_code == 200


# 已进入停机收尾阶段即摘流量,不得再访问正在关闭的依赖。
async def test_not_ready_during_shutdown(session_factory):
    redis = AsyncMock()
    app = create_app(session_factory=session_factory, redis_client=redis, llm=object())
    async with _client(app) as client:
        async def shutdown():
            assert (await client.get("/readyz")).status_code == 503
            redis.ping.assert_not_awaited()

        app.state.run_manager = AsyncMock(shutdown=shutdown)
        async with app.router.lifespan_context(app):
            pass


@pytest.mark.parametrize("failure", ["start", "run_start", "run", "redis"])
# 启动或某步关停抛错时,后续步骤仍按序执行,并向服务进程报告失败。
async def test_lifespan_failure_still_cleans_up(monkeypatch, failure):
    calls = []

    def step(name):
        async def invoke():
            calls.append(name)
            if name == failure:
                raise RuntimeError(name)
        return invoke

    engine = Mock(dispose=step("engine"))
    redis = Mock(aclose=step("redis"))
    monkeypatch.setattr("server.api.app.make_engine", lambda url, **kw: engine)
    monkeypatch.setattr("server.api.app.redis_from_url", lambda *a, **kw: redis)
    app = create_app(llm=object())
    app.state.liveness = Mock(start=step("start"), stop_reaper=step("reaper"), stop=step("heartbeat"))
    app.state.run_manager = AsyncMock(start=step("run_start"), shutdown=step("run"))
    app.state.task_manager.shutdown = step("task")
    with pytest.raises(RuntimeError, match=failure):
        async with app.router.lifespan_context(app):
            pass
    expected_start = ["start"] if failure == "start" else ["start", "run_start"]
    assert calls == expected_start + ["reaper", "run", "task", "heartbeat", "redis", "engine"]


# 管理器收尾卡住时有界退出,继续停心跳与后续任务,不关闭注入的 Redis 和数据库。
async def test_lifespan_deadline_and_external_ownership(monkeypatch, session_factory, caplog):
    redis = AsyncMock()
    app = create_app(session_factory=session_factory, redis_client=redis, llm=object())
    monkeypatch.setattr("server.api.app.MANAGER_SHUTDOWN_SECONDS", 0.05)
    dispose = AsyncMock()
    monkeypatch.setattr(type(session_factory.kw["bind"]), "dispose", dispose)
    app.state.run_manager = AsyncMock(shutdown=asyncio.Event().wait)
    app.state.task_manager.shutdown = AsyncMock()
    async with asyncio.timeout(1):
        with pytest.raises(TimeoutError):
            async with app.router.lifespan_context(app):
                pass
    assert "run_manager" in caplog.text
    app.state.task_manager.shutdown.assert_awaited_once()
    redis.delete.assert_awaited_once()
    redis.aclose.assert_not_awaited()
    dispose.assert_not_awaited()


# 服务创建的模型与对象存储客户端随应用关闭,调用方注入的由调用方释放。
async def test_lifespan_owns_only_default_clients(monkeypatch, patch_config, session_factory):
    patch_config({
        "s3": {
            "endpoint_url": "https://storage.example",
            "access_key": "test",
            "secret_key": "test",
            "bucket": "bucket",
        },
    })
    llm_client = AsyncMock()
    s3_client = Mock()
    monkeypatch.setattr("server.llm.openai_client.AsyncOpenAI", lambda **kw: llm_client)
    monkeypatch.setattr("server.storage.s3.boto3.client", lambda *a, **kw: s3_client)
    monkeypatch.setattr("server.api.app.RunManager", Mock(side_effect=lambda **kw: AsyncMock()))
    app = create_app(session_factory=session_factory, redis_client=AsyncMock())
    async with app.router.lifespan_context(app):
        pass
    llm_client.close.assert_awaited_once()
    s3_client.close.assert_called_once()
    external = AsyncMock()
    app = create_app(session_factory=session_factory, redis_client=AsyncMock(), llm=external, storage=external)
    async with app.router.lifespan_context(app):
        pass
    external.aclose.assert_not_awaited()
