"""HTTP request/response schemas."""

from pydantic import BaseModel, Field


class ChatRequest(BaseModel):
    """Client holds the conversation; it sends the full message list and
    echoes back the `messages` from the `done` event on the next request."""

    messages: list[dict] = Field(min_length=1)
