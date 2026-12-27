"""入口:建表 + seed 默认 agent,然后起服务。"""

import argparse
import asyncio
import logging

import uvicorn

from server.api.app import create_app
from server.db import agents as store
from server.db.base import init_db, make_engine, make_session_factory
from server.settings import load_settings


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--init-only", action="store_true", help="仅初始化数据库并写入默认 agent,不启动 HTTP 服务")
    args = parser.parse_args()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("server").setLevel(logging.INFO)
    settings = load_settings()

    # init 用独立的 engine,跑完就释放 —— 不跨 event loop 持有连接
    # 注意:多实例下启动期不做全表 running 清扫,失联实例的僵尸记录由心跳 + Reaper 异步回收
    async def init() -> None:
        engine = make_engine(settings.database_url, pool_options=settings.mysql_pool_options)
        try:
            await init_db(engine)
            factory = make_session_factory(engine)
            async with factory() as session:
                await store.seed_default(session)
        finally:
            await engine.dispose()

    asyncio.run(init())
    if not args.init_only:
        # Uvicorn 在 lifespan.shutdown 之前等 HTTP 请求;无限 SSE 必须有排空期限。
        uvicorn.run(
            create_app(settings=settings), host=settings.server_host, port=settings.server_port,
            timeout_graceful_shutdown=10,
        )
