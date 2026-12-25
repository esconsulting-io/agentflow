"""Public durable conversation recovery wire contract.

The snapshot/delta reuse the timeline's metadata, run and marker DTOs. Rendered
messages and domain payloads retain the timeline's flexible JSON contract.
"""

from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, RootModel

from agentflow_core.conversation_scope import ConversationCreationScopeAttribution, UnrecordedConversationCreationScope
from agentflow_core.database.base import (
    ConversationMarkerKind,
    ConversationMarkerSourceType,
    ConversationMarkerState,
    ConversationOriginType,
    ConversationPartFeedback,
    ConversationRunStatus,
)
from agentflow_core.database.goal_vocabulary import GoalRunStatus

CONVERSATION_LAST_MESSAGE_AT_DESCRIPTION = (
    "Bumped only by user-visible parts so the SPA's unread blue-dot ignores "
    "tool/system/sub-agent activity. ``updated_at`` still bumps on every part "
    "insert (sidebar sort + change detection)."
)


class ConversationMetadataResponse(BaseModel):
    """Canonical conversation metadata response."""

    id: str
    title: str | None = None
    agent_id: str | None = None
    owner_user_id: str | None = None
    creation_scope: ConversationCreationScopeAttribution = Field(
        default_factory=lambda: UnrecordedConversationCreationScope(status="unknown")
    )
    created_at: str
    updated_at: str
    is_active: bool
    metadata: dict[str, Any]
    origin_type: ConversationOriginType
    origin_id: str | None = None
    origin_metadata: dict[str, Any] | None = None
    last_read_at: str | None = None
    last_message_at: str | None = Field(default=None, description=CONVERSATION_LAST_MESSAGE_AT_DESCRIPTION)
    has_active_generation: bool = False
    latest_run_status: ConversationRunStatus | None = None
    message_count: int | None = None
    attention_status: Literal["needs_approval", "needs_reply", "needs_review"] | None = None
    active_goal_attention_since: str | None
    has_active_goal: bool = False
    active_goal_id: str | None = None
    active_goal_status: GoalRunStatus | None = None
    active_goal_version: int | None = None
    access_level: Literal["owner", "editor", "viewer"] | None = None


class ConversationRunResponse(BaseModel):
    """Response body for a conversation run row."""

    id: str
    conversation_id: str
    message_id: str | None = None
    root_call_id: str | None = None
    user_id: str | None = None
    status: ConversationRunStatus
    started_at: str
    updated_at: str
    completed_at: str | None = None
    error_info: dict[str, Any] | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class ConversationMarkerResponse(BaseModel):
    """Response body for a conversation marker row."""

    id: str
    conversation_id: str
    user_id: str | None = None
    kind: ConversationMarkerKind
    state: ConversationMarkerState
    source_type: ConversationMarkerSourceType | None = None
    source_id: str | None = None
    value: dict[str, Any]
    created_at: str
    updated_at: str
    resolved_at: str | None = None


class _RecoveryWireModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class ConversationStreamCursor(_RecoveryWireModel):
    """State fingerprint inputs; only event_id is an opaque reconnect token.

    Signatures are compared as opaque JSON, not decoded to reconstruct history.
    """

    max_seq: int = Field(ge=0)
    part_count: int = Field(ge=0)
    parts_latest_time: str | None
    run_count: int = Field(ge=0)
    marker_count: int = Field(ge=0)
    conversation_updated_at: str
    run_statuses: dict[str, ConversationRunStatus]
    run_signatures: list[dict[str, Any]]
    active_run_ids: list[str]
    streaming_part_ids: list[str]
    streaming_text_count: int = Field(ge=0)
    streaming_text_signature: str | None
    pending_execution_part_ids: list[str]
    pending_execution_count: int = Field(ge=0)
    pending_execution_signature: str | None
    pending_collaboration: bool
    marker_signatures: list[ConversationMarkerResponse]
    conversation_replay_version: int = Field(ge=0)
    budget_warning_signatures: dict[str, dict[str, Any]]


class ConversationStreamSnapshot(_RecoveryWireModel):
    conversation: ConversationMetadataResponse
    messages: list[dict[str, Any]]
    runs: list[ConversationRunResponse]
    markers: list[ConversationMarkerResponse]
    is_active: bool
    active_run_ids: list[str]
    cursor: ConversationStreamCursor


class ConversationStreamPartDelta(_RecoveryWireModel):
    """Public status/feedback patch; full execution content stays in messages."""

    id: str
    part_type: str
    seq: int
    status: str | None
    feedback: ConversationPartFeedback | None
    feedback_updated_at: str | None


class ConversationStreamDelta(ConversationStreamSnapshot):
    removed_message_ids: list[str]
    changed_parts: list[ConversationStreamPartDelta]
    removed_part_ids: list[str]


class ConversationStreamUpdate(_RecoveryWireModel):
    conversation_id: str
    cursor: ConversationStreamCursor
    delta: ConversationStreamDelta


class ConversationStreamComplete(_RecoveryWireModel):
    conversation_id: str
    cursor: ConversationStreamCursor


class ConversationStreamWatchdog(_RecoveryWireModel):
    mode: Literal["redis_shared_best_effort"]
    attached_root_call_ids: list[str]
    failed_root_call_ids: list[str]


class ConversationStreamRecovery(_RecoveryWireModel):
    mode: Literal["snapshot"] | None = None
    requested_cursor: str | None = None
    last_seen_seq: int | None = None
    detached_run_watchdog: ConversationStreamWatchdog | None = None


class _ConversationStreamFrame(_RecoveryWireModel):
    event_id: str
    conversation_id: str
    timestamp: str
    seq: int = Field(ge=0)


class ConversationSnapshotFrame(_ConversationStreamFrame):
    type: Literal["conversation_snapshot"]
    content: ConversationStreamSnapshot
    recovery: ConversationStreamRecovery | None = None


class ConversationUpdateFrame(_ConversationStreamFrame):
    type: Literal["conversation_update"]
    content: ConversationStreamUpdate


class ConversationCompleteFrame(_ConversationStreamFrame):
    type: Literal["conversation_stream_complete"]
    content: ConversationStreamComplete


class ConversationStreamEvent(
    RootModel[
        Annotated[
            ConversationSnapshotFrame | ConversationUpdateFrame | ConversationCompleteFrame, Field(discriminator="type")
        ]
    ]
):
    """One decoded SSE data object; reconnect starts with a full current snapshot."""

    model_config = ConfigDict(hide_input_in_errors=True)


CONVERSATION_STREAM_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "content": {
            "text/event-stream": {
                "schema": {"type": "string"},
                "x-sse-data-schema": {"$ref": "#/components/schemas/ConversationStreamEvent"},
            }
        }
    },
}
