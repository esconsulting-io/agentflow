"""Channel-owned verified input enters the ordinary runtime through this contract."""

from collections.abc import AsyncIterable, Awaitable
from typing import Any, Protocol

from pydantic import BaseModel, ConfigDict, Field

from agentflow_core.utils.inline_prompt_block import InlinePromptBlock


class ChannelRuntimeRequest(BaseModel):
    """Only channel input metadata; omitted fields retain the ordinary start defaults."""

    model_config = ConfigDict(extra="forbid", strict=True, frozen=True)

    agent_ref: str = Field(min_length=1)
    message: str
    message_id: str = Field(min_length=1)
    origin_type: str | None = None
    origin_id: str | None = None
    origin_metadata: dict[str, Any] | None = None
    context_refs: list[dict[str, Any]] | None = None
    attachment_ids: list[str] | None = None
    session_context: dict[str, Any] | None = None
    prompt_blocks: list[InlinePromptBlock] | None = None
    stream: bool = True
    conversation_id: str | None = None
    title: str | None = None
    regenerate_after_user_part_id: str | None = None


class ChannelRuntimeService(Protocol):
    """Integration-owned output consumes public events from the app-owned runtime."""

    def stream_turn(self, request: ChannelRuntimeRequest) -> AsyncIterable[Any] | Awaitable[AsyncIterable[Any]]: ...
