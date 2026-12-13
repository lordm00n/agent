"""入口:建表 + seed 默认 agent,然后起服务。"""

import asyncio

import uvicorn

from server.api.app import create_app
from server.db import agents as store
from server.db import sessions as session_store
from server.db import tasks as task_store
from server.db.base import init_db, make_engine, make_session_factory
from server.settings import load_settings


def main() -> None:
    settings = load_settings()

    # init 用独立的 engine,跑完就释放 —— 不跨 event loop 持有连接
    async def init() -> None:
        engine = make_engine(settings.database_url)
        await init_db(engine)
        factory = make_session_factory(engine)
        async with factory() as session:
            await store.seed_default(session)
            # A1 边界:上次进程遗留的 running 不续跑,统一清扫为 interrupted
            await session_store.interrupt_stale_runs(session)
            await task_store.interrupt_stale_tasks(session)
        await engine.dispose()

    asyncio.run(init())
    uvicorn.run(create_app(settings=settings), host="127.0.0.1", port=8000)
