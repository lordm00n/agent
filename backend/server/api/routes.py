"""HTTP layer: route + app factory. Protocol concerns only, no loop logic."""

from collections.abc import AsyncIterator

from fastapi import FastAPI
from fastapi.responses import StreamingResponse

from server.agent.events import to_sse
from server.agent.loop import agent_loop
from server.api.schemas import ChatRequest
from server.llm.openai_client import OpenAIClient
from server.settings import Settings, load_settings
from server.tools.builtin import default_registry


def create_app(llm=None, registry=None, settings: Settings | None = None) -> FastAPI:
    """Wire the app; llm/registry injectable for tests."""
    app = FastAPI(title="agent")
    settings = settings or load_settings()
    llm = llm or OpenAIClient(settings)
    registry = registry or default_registry(settings.workspace_root)

    async def sse(req: ChatRequest) -> StreamingResponse:
        async def gen() -> AsyncIterator[str]:
            async for event in agent_loop(list(req.messages), llm, registry):
                yield to_sse(event)

        return StreamingResponse(gen(), media_type="text/event-stream")

    app.post("/api/v1/chat")(sse)
    return app
