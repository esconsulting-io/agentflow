"""Response models of the conversation debug trace and request-snapshot endpoints."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from agentflow_core.request_capture import CaptureReason
from agentflow_core.request_snapshots.llm_request_snapshot_service import HistoryScope


class ConversationRequestSnapshotResponse(BaseModel):
    """Debug response for the stored provider request input for one LLM call."""

    conversation_id: str
    call_id: str
    source: Literal["llm_request_snapshots"]
    snapshot: dict[str, Any]


class ConversationRequestSnapshotMetadataResponse(BaseModel):
    """What was stored for one provider request, without its content.

    The content (system prefix, messages, tools, provider request) and its fidelity check are served by
    ``GET /conversations/{conversation_id}/calls/{call_id}/request-snapshot?usage_event_key=...``.
    """

    usage_event_key: str
    call_id: str | None
    created_at: datetime
    capture_reason: CaptureReason | None = Field(description="Null for rows written before the reason was recorded.")
    history_scope: HistoryScope
    params: dict[str, Any] = Field(description="The request's sampling settings, without the provider request.")
    system_hash: str = Field(description="SHA-256 (hex) of the stored system/developer prefix.")
    tools_hash: str | None = Field(description="SHA-256 (hex) of the stored tool schema; null for calls without tools.")
    messages_hash: str = Field(description="SHA-256 (hex) of the request's message array.")
    provider_request_hash: str | None = Field(
        description=(
            "SHA-256 (hex) of the provider request when it is stored as one blob; null when it is stored as "
            "per-message pieces, inline in params by an older release, or was not captured."
        )
    )
    system_bytes: int | None = Field(
        description="Uncompressed canonical JSON byte length of the system prefix; null when its blob is gone."
    )
    tools_bytes: int | None = Field(
        description="Uncompressed canonical JSON byte length of the tool schema; null without tools or blob."
    )
    messages_bytes: int | None = Field(
        description=(
            "Uncompressed canonical JSON byte length of the message array (summed from its pieces when stored "
            "per message); null when the messages were not retained."
        )
    )
    provider_request_bytes: int | None = Field(
        description=(
            "Uncompressed canonical JSON byte length of the provider request (summed from its pieces when stored "
            "per piece); null when it was not captured, is stored inline in params, or a piece is gone."
        )
    )
    has_request_messages: bool = Field(description="Whether the exact request messages are retained.")


class ConversationTraceCallResponse(BaseModel):
    """Joined debug view for one provider call in a conversation."""

    call_id: str | None = None
    usage_event_key: str | None = None
    request_snapshot_metadata: ConversationRequestSnapshotMetadataResponse | None = None
    usage: dict[str, Any] | None = None
    phase_timings: list[dict[str, Any]] = Field(default_factory=list)
    child_parts: list[dict[str, Any]] = Field(default_factory=list)


class ConversationTraceResponse(BaseModel):
    """Joined request, usage, phase, and part trace for a conversation."""

    conversation_id: str
    source: Literal["llm_usage_events+llm_request_snapshots+conversation_parts"]
    call_count: int
    calls: list[ConversationTraceCallResponse]
