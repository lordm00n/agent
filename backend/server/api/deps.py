"""FastAPI dependencies."""

from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncSession


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """每请求一个 session,来自 app.state.session_factory。"""
    async with request.app.state.session_factory() as session:
        yield session
