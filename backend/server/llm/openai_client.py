"""OpenAI SDK boundary: translate SDK stream chunks into provider-neutral events."""

from collections.abc import AsyncIterator
from dataclasses import dataclass

from openai import AsyncOpenAI

from server.settings import Settings


@dataclass
class TextDelta:
    content: str


@dataclass
class ToolCallDelta:
    index: int
    id: str | None
    name: str | None
    args_fragment: str


@dataclass
class Finish:
    reason: str


StreamEvent = TextDelta | ToolCallDelta | Finish


class OpenAIClient:
    def __init__(self, settings: Settings):
        self._settings = settings
        self._client = AsyncOpenAI(api_key=settings.api_key, base_url=settings.base_url)

    async def stream(self, messages: list, tools: list) -> AsyncIterator[StreamEvent]:
        """Stream one chat completion, yielding neutral stream events."""
        response = await self._client.chat.completions.create(
            model=self._settings.model,
            messages=messages,
            tools=tools or None,
            stream=True,
        )
        async for chunk in response:
            for choice in chunk.choices or []:
                delta = choice.delta
                if delta and delta.content:
                    yield TextDelta(content=delta.content)
                for tc in (delta.tool_calls if delta else None) or []:
                    yield ToolCallDelta(
                        index=tc.index,
                        id=tc.id,
                        name=tc.function.name if tc.function else None,
                        args_fragment=(tc.function.arguments if tc.function else None) or "",
                    )
                if choice.finish_reason:
                    yield Finish(reason=choice.finish_reason)
