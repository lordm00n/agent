"""多实例存活性(P0-1)测试:启动行为、Redis 心跳、NX 锁 Reaper、优雅停机与双实例协同。"""

import asyncio

import pytest
from fakeredis import FakeAsyncRedis
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from server.agent.events import ErrorEvent
from server.agent.runner import RunManager, RunSetupFailed
from server.api.app import create_app
from server.db import agents as agent_store
from server.db import sessions as session_store
from server.db import tasks as task_store
from server.db.base import init_db
from server.liveness import InstanceLiveness, REAPER_LOCK_KEY, alive_key
from server.llm.openai_client import Finish, TextDelta
from server.settings import Settings
from server.tools.registry import ToolRegistry


class FakeRedis:
    """支持 TTL、SET NX EX、MGET、DELETE 及可控故障注入的内存 Redis 替身。"""

    def __init__(self):
        self.now = 0.0
        self._data: dict[str, tuple[str, float | None]] = {}
        self.fail_on: set[str] = set()

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def _get(self, key: str) -> str | None:
        entry = self._data.get(key)
        if entry is None:
            return None
        val, exp = entry
        if exp is not None and self.now >= exp:
            del self._data[key]
            return None
        return val

    async def set(self, key: str, value: str, ex: int | None = None, nx: bool = False) -> bool:
        if "set" in self.fail_on:
            raise ConnectionError("redis set down")
        if nx and self._get(key) is not None:
            return False
        exp = self.now + ex if ex is not None else None
        self._data[key] = (value, exp)
        return True

    async def mget(self, keys: list[str]) -> list[str | None]:
        if "mget" in self.fail_on:
            raise ConnectionError("redis mget down")
        return [self._get(k) for k in keys]

    async def delete(self, key: str) -> int:
        if "delete" in self.fail_on:
            raise ConnectionError("redis delete down")
        return 1 if self._data.pop(key, None) is not None else 0


class BlockingLLM:
    """发完一个文本增量后阻塞,供优雅停机测试验证运行中的 run 被正确收尾。"""

    def __init__(self):
        self.started = asyncio.Event()
        self.release = asyncio.Event()

    async def stream(self, messages, tools):
        yield TextDelta("working...")
        self.started.set()
        await self.release.wait()
        yield Finish("stop")


def _settings(tmp_path) -> Settings:
    return Settings(
        api_key="sk-test",
        base_url=None,
        model="test",
        workspace_root=str(tmp_path),
        database_url="sqlite+aiosqlite://",
        jwt_secret="test-secret",
        redis_url="redis://localhost:6379/0",
        token_ttl_secs=7200,
        sandbox_local_simulation=True,
    )


# 场景 1:存量表的属主列与索引由手动 DDL 管理,启动时不补列也不补索引
async def test_init_db_leaves_existing_owner_schema_untouched():
    engine = create_async_engine("sqlite+aiosqlite://")
    try:
        async with engine.begin() as conn:
            await conn.execute(text("CREATE TABLE runs (status TEXT, trigger TEXT)"))
            await conn.execute(text("CREATE TABLE background_tasks (status TEXT, owner_instance_id TEXT)"))
        await init_db(engine)
        async with engine.connect() as conn:
            columns = await conn.scalars(text("SELECT name FROM pragma_table_info('runs')"))
            assert "owner_instance_id" not in columns
            assert not (await conn.execute(text("PRAGMA index_list(background_tasks)"))).all()
    finally:
        await engine.dispose()


# 场景 2:InstanceLiveness 启动写入心跳 key(带 TTL),关停时主动删除自身心跳 key
async def test_liveness_heartbeat_start_and_stop(session_factory):
    redis = FakeRedis()
    live = InstanceLiveness(
        session_factory=session_factory,
        redis_client=redis,
        instance_id="node-a",
        heartbeat_interval=60.0,
        heartbeat_ttl=30,
        reaper_interval=60.0,
    )
    await live.start()
    assert await redis.mget([alive_key("node-a")]) == ["1"]

    await live.stop()
    assert await redis.mget([alive_key("node-a")]) == [None]


# 场景 3:Reaper 仅回收失联实例与无属主(旧数据)的 running 记录,绝不误杀心跳存活的健康实例
async def test_reaper_interrupts_only_dead_and_ownerless_rows(session_factory):
    redis = FakeRedis()
    await redis.set(alive_key("node-alive"), "1", ex=30)

    async with session_factory() as s:
        sess_alive, run_alive = await session_store.create_session_and_run(
            s, user_id="u1", agent_id="a1", title="alive", prompt="q",
            initial_messages=[{"role": "user", "content": "q"}], owner_instance_id="node-alive",
        )
        sess_dead, run_dead = await session_store.create_session_and_run(
            s, user_id="u1", agent_id="a1", title="dead", prompt="q",
            initial_messages=[{"role": "user", "content": "q"}], owner_instance_id="node-dead",
        )
        sess_legacy, run_legacy = await session_store.create_session_and_run(
            s, user_id="u1", agent_id="a1", title="legacy", prompt="q",
            initial_messages=[{"role": "user", "content": "q"}], owner_instance_id="",
        )
        task_alive = await task_store.create_task(
            s, session_id=sess_alive.id, user_id="u1", agent_id="a1",
            origin_run_id=run_alive.id, tool_call_id="c1", tool_name="bash", args={},
            owner_instance_id="node-alive",
        )
        task_dead = await task_store.create_task(
            s, session_id=sess_dead.id, user_id="u1", agent_id="a1",
            origin_run_id=run_dead.id, tool_call_id="c2", tool_name="bash", args={},
            owner_instance_id="node-dead",
        )

    reaper = InstanceLiveness(session_factory=session_factory, redis_client=redis, instance_id="node-reaper")
    reaped_runs, reaped_tasks = await reaper.reap_once()
    assert (reaped_runs, reaped_tasks) == (2, 1)

    async with session_factory() as s:
        assert (await session_store.get_run(s, run_alive.id)).status == "running"
        r_dead = await session_store.get_run(s, run_dead.id)
        r_legacy = await session_store.get_run(s, run_legacy.id)
        assert r_dead.status == "interrupted" and r_dead.error == "instance lost"
        assert r_legacy.status == "interrupted" and r_legacy.error == "instance lost"

        assert (await task_store.get_task(s, task_alive.id)).status == "running"
        t_dead = await task_store.get_task(s, task_dead.id)
        assert t_dead.status == "interrupted" and t_dead.error == "instance lost" and t_dead.notice_delivered is False


# 场景 4:Redis SET NX EX 锁保证同一巡检窗口内全集群仅 1 个实例执行,锁过期后下一轮可正常接手
async def test_reaper_nx_lock_elects_single_runner_per_cycle(session_factory):
    redis = FakeRedis()
    async with session_factory() as s:
        _, run_dead_1 = await session_store.create_session_and_run(
            s, user_id="u1", agent_id="a1", title="d1", prompt="q",
            initial_messages=[{"role": "user", "content": "q"}], owner_instance_id="node-dead",
        )

    r_a = InstanceLiveness(session_factory=session_factory, redis_client=redis, instance_id="node-a", reaper_lock_ttl=25)
    r_b = InstanceLiveness(session_factory=session_factory, redis_client=redis, instance_id="node-b", reaper_lock_ttl=25)

    # 第一轮:node-a 抢锁成功并回收 run_dead_1
    assert await r_a.reap_once() == (1, 0)
    assert await redis.mget([REAPER_LOCK_KEY]) == ["node-a"]

    # 锁仍在有效期内新增僵尸行:node-b 抢不到 NX 锁直接跳过
    async with session_factory() as s:
        _, run_dead_2 = await session_store.create_session_and_run(
            s, user_id="u1", agent_id="a1", title="d2", prompt="q",
            initial_messages=[{"role": "user", "content": "q"}], owner_instance_id="node-dead",
        )
    assert await r_b.reap_once() == (0, 0)
    async with session_factory() as s:
        assert (await session_store.get_run(s, run_dead_2.id)).status == "running"

    # 25 秒锁过期后,下一轮 node-b 顺利抢锁并回收 run_dead_2
    redis.advance(26)
    assert await r_b.reap_once() == (1, 0)
    async with session_factory() as s:
        assert (await session_store.get_run(s, run_dead_1.id)).status == "interrupted"
        assert (await session_store.get_run(s, run_dead_2.id)).status == "interrupted"


# 场景 5:Redis 心跳校验异常时 Reaper fail-safe 跳过本轮,绝不误杀存活实例的 running 记录
async def test_reaper_fail_safe_when_redis_mget_errors(session_factory):
    redis = FakeRedis()
    async with session_factory() as s:
        _, run = await session_store.create_session_and_run(
            s, user_id="u1", agent_id="a1", title="t", prompt="q",
            initial_messages=[{"role": "user", "content": "q"}], owner_instance_id="node-other",
        )

    redis.fail_on.add("mget")
    reaper = InstanceLiveness(session_factory=session_factory, redis_client=redis, instance_id="node-reaper")
    assert await reaper.reap_once() == (0, 0)
    async with session_factory() as s:
        assert (await session_store.get_run(s, run.id)).status == "running"


# 场景 6:RunManager 优雅停机取消本实例活跃 run 并标 interrupted(非 cancelled)、向订阅者发终局错误并拒接新 run
async def test_run_manager_graceful_shutdown_interrupts_only_own_runs(session_factory, tmp_path):
    async with session_factory() as s:
        agent = await agent_store.create_agent(s, name="bot")
        _, other_run = await session_store.create_session_and_run(
            s, user_id="u1", agent_id=agent.id, title="other", prompt="hi",
            initial_messages=[{"role": "user", "content": "hi"}], owner_instance_id="node-other",
        )

    llm = BlockingLLM()
    rm = RunManager(
        session_factory=session_factory,
        llm=llm,
        registry=ToolRegistry(),
        workspace_root=str(tmp_path),
        instance_id="node-self",
    )
    _, own_run_id = await rm.start_run(user_id="u1", agent_id=agent.id, session_id=None, content="hello")
    await asyncio.wait_for(llm.started.wait(), timeout=2.0)

    received = []

    async def _consume():
        async for _, ev in rm.subscribe(own_run_id):
            received.append(ev)

    sub_task = asyncio.create_task(_consume())
    await asyncio.sleep(0.02)

    await rm.shutdown()
    await asyncio.wait_for(sub_task, timeout=2.0)

    # 订阅者收到终局 ErrorEvent,DB 标记 interrupted(而非 cancelled),且其他实例 run 保持 running
    assert isinstance(received[-1], ErrorEvent) and received[-1].message == "server shutdown"
    async with session_factory() as s:
        own = await session_store.get_run(s, own_run_id)
        other = await session_store.get_run(s, other_run.id)
    assert own.status == "interrupted" and own.error == "server shutdown" and own.owner_instance_id == "node-self"
    assert other.status == "running"

    # 停机中拒绝接新 run
    with pytest.raises(RunSetupFailed, match="shutting down"):
        await rm.start_run(user_id="u1", agent_id=agent.id, session_id=None, content="late")


# 场景 7:双实例共享 DB 与 Redis:node-b 启动不误杀 node-a;node-a 崩溃心跳超时后由 node-b Reaper 接管回收
async def test_two_instances_crash_recovery_via_reaper(session_factory, tmp_path):
    redis = FakeAsyncRedis(decode_responses=True)
    async with session_factory() as s:
        agent = await agent_store.create_agent(s, name="bot")

    llm_a = BlockingLLM()
    app_a = create_app(
        llm=llm_a, registry=ToolRegistry(), session_factory=session_factory,
        settings=_settings(tmp_path), redis_client=redis, instance_id="node-a",
    )
    app_b = create_app(
        llm=BlockingLLM(), registry=ToolRegistry(), session_factory=session_factory,
        settings=_settings(tmp_path), redis_client=redis, instance_id="node-b",
    )

    async with app_a.router.lifespan_context(app_a):
        _, run_a = await app_a.state.run_manager.start_run("u1", agent.id, None, "work")
        await asyncio.wait_for(llm_a.started.wait(), timeout=2.0)

        # node-b 扩容启动:不得误杀 node-a 正在跑的 run
        async with app_b.router.lifespan_context(app_b):
            async with session_factory() as s:
                assert (await session_store.get_run(s, run_a)).status == "running"

            # 模拟 node-a 突发崩溃(不走优雅停机),其 DB 行残留在 running、但心跳在 30s 后过期
            async with session_factory() as s:
                sess_crashed, run_crashed = await session_store.create_session_and_run(
                    s, user_id="u1", agent_id=agent.id, title="crash", prompt="q",
                    initial_messages=[{"role": "user", "content": "q"}], owner_instance_id="node-crashed",
                )
                task_crashed = await task_store.create_task(
                    s, session_id=sess_crashed.id, user_id="u1", agent_id=agent.id,
                    origin_run_id=run_crashed.id, tool_call_id="c1", tool_name="bash", args={},
                    owner_instance_id="node-crashed",
                )
            await redis.set(alive_key("node-crashed"), "1", ex=30)
            # 心跳尚未过期:Reaper 不动它
            assert await app_b.state.liveness.reap_once() == (0, 0)

            # 模拟下一巡检窗口 node-crashed 心跳和本轮锁均过期,其余节点仍存活
            await redis.delete(alive_key("node-crashed"), REAPER_LOCK_KEY)
            assert await app_b.state.liveness.reap_once() == (1, 1)

            async with session_factory() as s:
                assert (await session_store.get_run(s, run_a)).status == "running"
                assert (await session_store.get_run(s, run_crashed.id)).status == "interrupted"
                assert (await task_store.get_task(s, task_crashed.id)).status == "interrupted"

    # app_a 退出 lifespan 后触发优雅停机,run_a 自身也已收敛为 interrupted
    async with session_factory() as s:
        assert (await session_store.get_run(s, run_a)).status == "interrupted"
