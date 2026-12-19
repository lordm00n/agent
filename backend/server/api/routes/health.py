"""无需鉴权的进程存活与流量就绪探针。"""

import logging

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from server.db.base import ping_database
from server.deadline import bounded

logger = logging.getLogger(__name__)
router = APIRouter()
READINESS_SECONDS = 1.0
_HEADERS = {"Cache-Control": "no-store"}


@router.get("/healthz")
async def healthz() -> JSONResponse:
    return JSONResponse({"status": "ok"}, headers=_HEADERS)


@router.get("/readyz")
async def readyz(request: Request) -> JSONResponse:
    state = request.app.state
    dependency = "database"

    async def check() -> None:
        nonlocal dependency
        await ping_database(state.session_factory)
        dependency = "redis"
        if not await state.redis.ping():
            raise ConnectionError

    if not state.stopping:
        try:
            await bounded(check(), READINESS_SECONDS)
        except Exception as exc:
            # 驱动异常可能带 DSN,仅记录依赖和异常类型。
            logger.warning("readiness check failed: %s (%s)", dependency, type(exc).__name__)
        else:
            if not state.stopping:
                return JSONResponse({"status": "ready"}, headers=_HEADERS)
    return JSONResponse({"status": "not_ready"}, status_code=503, headers=_HEADERS)
