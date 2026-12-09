"""Response models of the conversation debug trace and request-snapshot endpoints."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field


class ConversationRequestSnapshotResponse(BaseModel):
    """Debug response for the stored provider request input for one LLM call."""

    conversation_id: str
    call_id: str
    source: Literal["llm_request_snapshots"]
    snapshot: dict[str, Any]


class ConversationTraceCallResponse(BaseModel):
    """Joined debug view for one provider call in a conversation."""

    call_id: str | None = None
    usage_event_key: str | None = None
    request_snapshot: dict[str, Any] | None = None
    usage: dict[str, Any] | None = None
    phase_timings: list[dict[str, Any]] = Field(default_factory=list)
    child_parts: list[dict[str, Any]] = Field(default_factory=list)


class ConversationTraceResponse(BaseModel):
    """Joined request, usage, phase, and part trace for a conversation."""

    conversation_id: str
    source: Literal["llm_usage_events+llm_request_snapshots+conversation_parts"]
    call_count: int
    calls: list[ConversationTraceCallResponse]
