"""Conversation request and response models and their projections."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
import re
from typing import Annotated, Any, Literal, cast

from fastapi import Depends
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from agentflow_core.agent_lab.conversations import contains_agent_lab_metadata
from agentflow_core.app import agent_lab_sessions
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.conversations.budget_warning_service import BudgetWarningPayload
from agentflow_core.app.conversations.timeline_service import TimelineBuilder
from agentflow_core.app.endpoints.principal_guards import (
    MACHINE_CONVERSATIONS_DEBUG_SCOPE,
    is_tenant_admin_principal,
    principal_has_scope,
)
from agentflow_core.app.endpoints.shared import (
    ORIGIN_METADATA_MAX_BYTES,
    ConversationAccessPolicy,
    _validate_context_refs,
    _validate_json_object,
    _validate_origin_metadata,
    _validate_origin_string,
)
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.app.schemas.conversation_stream import (
    CONVERSATION_LAST_MESSAGE_AT_DESCRIPTION,
    ConversationMarkerResponse,
    ConversationMetadataResponse,
    ConversationRunResponse,
)
from agentflow_core.app.schemas.goals import (
    GoalOverviewResponse,
    goal_overview_response,
)
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.context.child_notice import CHILD_NOTICE_RESULT_KEY
from agentflow_core.context.saved_agent_definition import SavedAgentDefinition
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversation_scope import (
    ConversationCreationScopeAttribution,
    UnrecordedConversationCreationScope,
    creation_scope_attribution,
)
from agentflow_core.database import clock as database_clock
from agentflow_core.database.base import (
    AGENT_LAB_ORIGIN_TYPE,
    AGENT_TEXT_PART_TYPE,
    CONVERSATION_ATTENTION_PRIORITIES,
    CONVERSATION_ORIGIN_TYPES,
    EXPERIMENT_ORIGIN_TYPE,
    TEAMS_THREAD_ORIGIN_TYPE,
    ConversationData,
    ConversationGrantData,
    ConversationMarkerData,
    ConversationOriginType,
    ConversationPartData,
    ConversationRunData,
    ConversationRunStatus,
    is_user_visible_part,
)
from agentflow_core.database.child_notice_receipts import CHILD_NOTICE_RECEIPT_KEY
from agentflow_core.database.conversation_title_store import validate_title_metadata
from agentflow_core.database.goal_vocabulary import GoalRunStatus
from agentflow_core.database.response_write_fences import public_writer_metadata
from agentflow_core.datasets import DatasetColumn
from agentflow_core.error_codes import ErrorCode
from agentflow_core.goal_runs.goal_service import GoalService
from agentflow_core.goals.conversation_markers import goal_attention_marker_id, visible_goal_attention_marker
from agentflow_core.goals.metadata import (
    GOAL_METADATA_ACTIVE_ID_KEY,
    GOAL_METADATA_ACTIVE_STATUS_KEY,
    GOAL_METADATA_ACTIVE_VERSION_KEY,
    validate_goal_metadata_update,
)
from agentflow_core.goals.models import GOAL_OPEN_STATUSES, GoalSnapshot
from agentflow_core.guardrails.review import (
    guardrail_review_from_assistant_extra,
    guardrail_review_from_run_metadata,
)
from agentflow_core.identity.display import PrincipalDisplay
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.approval_models import ApprovalTimelineState
from agentflow_core.models.legacy_paging import DeprecatedOffset
from agentflow_core.utils.datetime_utils import as_utc_aware, utc_now_aware
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.validation import is_exact_str

CONVERSATION_TITLE_MAX_LENGTH = 255


def _strip_string(value: Any) -> Any:
    return value.strip() if isinstance(value, str) else value


AttentionStatusQuery = Literal["needs_approval", "needs_reply", "needs_review", "none"]
ConversationAccessLevelQuery = Literal["owner", "editor", "viewer"]
ConversationTitle = Annotated[
    str,
    BeforeValidator(_strip_string),
    Field(min_length=1, max_length=CONVERSATION_TITLE_MAX_LENGTH),
]
ConversationMarkerId = Annotated[str, Field(min_length=1, max_length=255)]


async def get_conversation_debug_principal(
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AuthenticatedPrincipal:
    detail = f"Conversation LLM debug output requires {MACHINE_CONVERSATIONS_DEBUG_SCOPE} or tenant admin scope."
    if principal_has_scope(current_user, MACHINE_CONVERSATIONS_DEBUG_SCOPE):
        return current_user
    if await is_tenant_admin_principal(current_user, detail=detail):
        return current_user
    raise ApiError(403, ErrorCode.CONVERSATION_DEBUG_ACCESS_REQUIRED, detail)


ConversationPartFeedbackValue = Literal["thumbs_up", "thumbs_down"]


class ConversationPartFeedbackRequest(BaseModel):
    """Request body for assistant-message feedback."""

    feedback: ConversationPartFeedbackValue | None


class ConversationPartFeedbackResponse(BaseModel):
    """Response body for assistant-message feedback updates."""

    success: bool
    conversation_id: str
    part_id: str
    feedback: ConversationPartFeedbackValue | None
    feedback_updated_at: str | None
    saved_agent_definition: SavedAgentDefinition | None = Field(
        default=None,
        description="Saved base definition of the unique final successful root request; excludes invocation overrides.",
    )


class ConversationMarkReadResponse(BaseModel):
    """Response body for the mark-read endpoint."""

    id: str
    last_read_at: str


class ConversationCreateRequest(BaseModel):
    """Request body for creating a persisted conversation shell."""

    model_config = ConfigDict(extra="forbid")

    agent_id: str | None = None
    title: ConversationTitle | None = None
    metadata: dict[str, Any] | None = None
    origin_type: str = "user_chat"
    origin_id: str | None = None
    origin_metadata: dict[str, Any] | None = None
    conversation_access: ConversationAccessPolicy | None = None
    context_refs: list[dict[str, Any]] | None = None

    @field_validator("origin_type", "origin_id")
    @classmethod
    def validate_optional_origin_strings(cls, v: str | None, info):
        return _validate_origin_string(v, info.field_name)

    @field_validator("origin_type")
    @classmethod
    def validate_origin_type(cls, v: str | None):
        if v is not None and v not in CONVERSATION_ORIGIN_TYPES:
            raise ValueError(f"'origin_type' must be one of: {', '.join(sorted(CONVERSATION_ORIGIN_TYPES))}")
        if v == AGENT_LAB_ORIGIN_TYPE:
            raise ValueError("'origin_type' is reserved for Agent Lab endpoints")
        if v == TEAMS_THREAD_ORIGIN_TYPE:
            raise ValueError("'teams_thread' origin is reserved for the Teams integration.")
        if v == EXPERIMENT_ORIGIN_TYPE:
            raise ValueError("'origin_type' is reserved for internal experiments")
        # Agent Lab-owned metadata keys are rejected for metadata and origin_metadata below.
        return v

    @field_validator("metadata", "origin_metadata")
    @classmethod
    def validate_metadata(cls, v: JsonObject | None, info):
        value = (
            _validate_origin_metadata(v)
            if info.field_name == "origin_metadata"
            else _validate_json_object(v, info.field_name, ORIGIN_METADATA_MAX_BYTES)
        )
        if info.field_name == "metadata":
            validate_goal_metadata_update(value)
            validate_title_metadata(value)
        if contains_agent_lab_metadata(value):
            raise ValueError("Agent Lab metadata keys are reserved for Agent Lab endpoints")
        if value is not None and any(key.startswith("llm_") for key in value):
            raise ValueError("'llm_' metadata keys hold runtime model state and cannot be set by clients")
        return value

    @field_validator("context_refs")
    @classmethod
    def validate_context_refs(cls, v: list[JsonObject] | None):
        return _validate_context_refs(v)

    @field_validator("agent_id")
    @classmethod
    def validate_agent_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not is_exact_str(value):
            raise ValueError("'agent_id' must be a non-empty canonical id")
        return value


class ConversationInfoResponse(BaseModel):
    """Admin-only conversation-level diagnostics shown in the chat header."""

    conversation_id: str
    owner_user_id: str | None = None
    total_cost_usd: str
    message_count: int
    tool_call_count: int
    artifact_count: int
    duration_seconds: int


class ConversationCreateResponse(BaseModel):
    """Response body for conversation creation."""

    conversation: ConversationMetadataResponse
    created: bool


class ConversationGrantRequest(BaseModel):
    """Request body for direct conversation sharing."""

    grantee_type: Literal["user", "tenant"]
    grantee_id: str
    # Owner is not shareable through this endpoint; creation owns that grant.
    access_level: Literal["editor", "viewer"]


class ConversationGrantResponse(BaseModel):
    """Active conversation grant response."""

    id: str
    conversation_id: str
    grantee_type: Literal["user", "tenant"]
    grantee_id: str
    access_level: Literal["owner", "editor", "viewer"]
    grant_source: str | None = None
    granted_by_user_id: str | None = None
    created_at: str
    updated_at: str


class ConversationGrantListResponse(BaseModel):
    """List of active conversation grants."""

    grants: list[ConversationGrantResponse]


class ConversationUpdateRequest(BaseModel):
    """Request body for updating conversation metadata."""

    model_config = ConfigDict(extra="forbid")

    title: ConversationTitle | None = None
    is_active: bool | None = None
    metadata: dict[str, Any] | None = None

    @model_validator(mode="before")
    @classmethod
    def _reject_reserved_origin_type_updates(cls, value: Any) -> Any:
        if isinstance(value, Mapping) and value.get("origin_type") == AGENT_LAB_ORIGIN_TYPE:
            raise ValueError("'origin_type' is reserved for Agent Lab endpoints")
        return value

    @field_validator("metadata")
    @classmethod
    def _reject_goal_summary_metadata(cls, value: dict[str, Any] | None) -> dict[str, Any] | None:
        validate_goal_metadata_update(value)
        validate_title_metadata(value)
        if contains_agent_lab_metadata(value):
            raise ValueError("Agent Lab metadata keys are reserved for Agent Lab endpoints")
        if value is not None and any(key.startswith("llm_") for key in value):
            raise ValueError("'llm_' metadata keys hold runtime model state and cannot be set by clients")
        return value

    @model_validator(mode="after")
    def _require_at_least_one_actionable_field(self) -> ConversationUpdateRequest:
        if any(v is not None for v in (self.title, self.is_active, self.metadata)):
            return self
        raise ValueError("At least one of 'title', 'is_active', or 'metadata' must be provided")


class ConversationCachedResultResponse(BaseModel):
    """Response body for cached result retrieval."""

    id: str
    conversation_id: str
    data: Any


class ConversationCachedResultItemsResponse(BaseModel):
    """Response body for cached result item retrieval."""

    cache_id: str
    conversation_id: str
    items: Any


_DATASET_CACHE_ID = re.compile(r"cr_[a-f0-9]{12}")


class ConversationDatasetPartialPeriods(BaseModel):
    column: str
    values: list[str]


class ConversationDatasetResponse(BaseModel):
    """Every row of a view-bindable dataset, resolved from its durable tool_response part."""

    cache_id: str
    tool_name: str
    tool_call_id: str
    created_at: str = Field(description="ISO-8601 instant the dataset was cached.")
    columns: list[DatasetColumn]
    rows: list[dict[str, Any]]
    total_rows: int
    truncated: bool = Field(description="True only when the source tool itself reported truncating its rows.")
    partial_periods: ConversationDatasetPartialPeriods | None = Field(
        description="Label-column values the source tool reports as partial periods; null when it declares none."
    )
    note: str | None = Field(description="Caption the source tool declares for views of this dataset, or null.")


class ConversationTitlesResponse(BaseModel):
    """Titles of the caller's conversations keyed by conversation id."""

    titles: dict[str, str]


class ConversationRunListResponse(BaseModel):
    """Response body for listing conversation runs."""

    runs: list[ConversationRunResponse]
    total: int
    limit: int
    offset: DeprecatedOffset = 0
    next_cursor: str | None = None


class ConversationMarkerListResponse(BaseModel):
    """Response body for listing conversation markers."""

    markers: list[ConversationMarkerResponse]
    total: int
    limit: int
    offset: DeprecatedOffset = 0
    next_cursor: str | None = None


class ConversationTimelineResponse(BaseModel):
    """Canonical conversation timeline response."""

    conversation: ConversationMetadataResponse
    messages: list[dict[str, Any]]
    markers: list[ConversationMarkerResponse]


class ConversationAttentionDismissRequest(BaseModel):
    """Request body for dismissing active attention banners."""

    model_config = ConfigDict(extra="forbid")

    marker_ids: list[ConversationMarkerId] = Field(min_length=1)

    @field_validator("marker_ids")
    @classmethod
    def _require_unique_marker_ids(cls, marker_ids: list[str]) -> list[str]:
        if len(marker_ids) != len(set(marker_ids)):
            raise ValueError("marker_ids must not contain duplicates")
        return marker_ids


class ConversationAttentionDismissResponse(BaseModel):
    """Response body for dismissed attention banners."""

    markers: list[ConversationMarkerResponse]


class ConversationMessageCreateRequest(BaseModel):
    """Request body for appending a manual user message."""

    role: Literal["user"]
    content: str
    message_id: str | None = None
    metadata: dict[str, Any] | None = None

    @field_validator("metadata")
    @classmethod
    def _reject_child_notice_metadata(cls, metadata: dict[str, Any] | None) -> dict[str, Any] | None:
        if metadata is not None and {CHILD_NOTICE_RESULT_KEY, CHILD_NOTICE_RECEIPT_KEY}.intersection(metadata):
            raise ValueError("Child-notice metadata is reserved for canonical delivery")
        return metadata


class ConversationMessageResponse(BaseModel):
    """Flat user/assistant message response."""

    id: str
    conversation_id: str
    role: Literal["user", "assistant"]
    content: str
    timestamp: str | None = None
    guardrails: dict[str, Any] | None = None


class ConversationMessageListResponse(BaseModel):
    """Paginated flat user/assistant message list."""

    messages: list[ConversationMessageResponse]
    total: int
    limit: int
    offset: DeprecatedOffset = 0
    next_cursor: str | None = None


class ConversationLlmMessageResponse(BaseModel):
    """Message payload as reconstructed for provider-facing LLM calls."""

    role: str | None = None
    content: Any = ""
    tool_calls: Any | None = None
    tool_call_id: str | None = None
    name: str | None = None


class ConversationLlmFinalStateResponse(BaseModel):
    """Final reconstructed LLM state for a conversation."""

    messages: list[ConversationLlmMessageResponse]
    note: str


class ConversationLlmRawPartResponse(BaseModel):
    """Raw conversation part included in the debug LLM-format response."""

    id: str
    part_type: str
    seq: int
    content: Any = None
    input_data: Any = None
    call_id: str | None = None
    parent_call_id: str | None = None
    tool_name: str | None = None
    status: str | None = None
    enrichment_data: Any = None
    feedback: str | None = None
    feedback_updated_at: str | None = None


class ConversationLlmFormatResponse(BaseModel):
    """Debug response showing the provider-facing message reconstruction."""

    conversation_id: str
    source: Literal["conversation_parts"]
    message_count: int
    final_state: ConversationLlmFinalStateResponse
    raw_parts: list[ConversationLlmRawPartResponse]


class _ConversationContextUsageResponseModel(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ConversationContextUsageCategorySummaryResponse(_ConversationContextUsageResponseModel):
    """Public context usage summary row for one category."""

    id: str
    label: str
    tokens: int
    item_count: int | None = None


class ConversationContextUsageSummaryResponse(_ConversationContextUsageResponseModel):
    """Public context usage summary for one assistant response."""

    version: Literal[1]
    categories: list[ConversationContextUsageCategorySummaryResponse]
    detail_available: bool
    input_tokens: int | None = None
    context_window_tokens: int | None = None
    usage_ratio: float | None = None


class ConversationContextUsageItemResponse(_ConversationContextUsageResponseModel):
    """Raw context detail item for one context usage category."""

    id: str
    label: str
    source_type: str
    tokens: int
    content: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)
    render_order: int


class ConversationContextUsageCategoryDetailResponse(_ConversationContextUsageResponseModel):
    """Context usage category with raw inspectable items."""

    id: str
    label: str
    tokens: int
    items: list[ConversationContextUsageItemResponse]


class ConversationContextUsageDetailPayloadResponse(_ConversationContextUsageResponseModel):
    """Agent Lab raw context usage detail payload."""

    version: Literal[1]
    model: str | None = None
    generated_at: str | None = None
    context_window_tokens: int | None = None
    categories: list[ConversationContextUsageCategoryDetailResponse]
    ordered_items: list[ConversationContextUsageItemResponse]


class ConversationContextUsageDetailResponse(_ConversationContextUsageResponseModel):
    """Agent Lab response for the context used by one assistant response."""

    conversation_id: str
    call_id: str
    source: Literal["execution_metrics.custom_metrics"]
    summary: ConversationContextUsageSummaryResponse
    detail: ConversationContextUsageDetailPayloadResponse


class ConversationSummary(BaseModel):
    """Summary of a conversation for list responses."""

    id: str
    title: str | None
    agent_id: str | None
    owner_user_id: str | None = None
    creation_scope: ConversationCreationScopeAttribution = Field(
        default_factory=lambda: UnrecordedConversationCreationScope(status="unknown")
    )
    created_at: str
    updated_at: str
    is_active: bool
    origin_type: ConversationOriginType
    origin_id: str | None = None
    origin_metadata: dict[str, Any] | None = None
    last_read_at: str | None = None
    last_message_at: str | None = Field(default=None, description=CONVERSATION_LAST_MESSAGE_AT_DESCRIPTION)
    has_active_generation: bool = False
    message_count: int | None = None
    feedback_summary: dict[str, bool] = Field(default_factory=lambda: {"positive": False, "negative": False})
    attention_status: Literal["needs_approval", "needs_reply", "needs_review"] | None = None
    active_goal_attention_since: str | None
    has_active_goal: bool = False
    active_goal_id: str | None = None
    active_goal_status: GoalRunStatus | None = None
    active_goal_version: int | None = None
    access_level: Literal["owner", "editor", "viewer"] | None = None


class ConversationCursorSummary(ConversationSummary):
    latest_run_status: ConversationRunStatus | None
    owner_principal: PrincipalDisplay | None = None


class ConversationListResponse(BaseModel):
    """Response for listing conversations."""

    model_config = ConfigDict(extra="forbid")

    conversations: list[ConversationCursorSummary]
    next_cursor: str | None
    has_more: bool


class ConversationCountsResponse(BaseModel):
    """Aggregate counts for the conversation inbox badges."""

    model_config = ConfigDict(extra="forbid")

    all: int
    read: int
    unread: int
    needs_approval: int
    needs_reply: int
    needs_review: int


class ConversationSearchResponse(BaseModel):
    """Response body for searching conversation chat history."""

    conversations: list[ConversationSummary]
    total: int
    limit: int
    query: str


def _to_iso(value: Any) -> str | None:
    if value is None:
        return None
    if hasattr(value, "isoformat"):
        return value.isoformat()
    return str(value)


def conversation_run_to_response(run: ConversationRunData) -> ConversationRunResponse:
    return ConversationRunResponse(
        id=run.id,
        conversation_id=run.conversation_id,
        message_id=run.message_id,
        root_call_id=run.root_call_id,
        user_id=run.user_id,
        status=run.status,
        started_at=_to_iso(run.started_at) or "",
        updated_at=_to_iso(run.updated_at) or "",
        completed_at=_to_iso(run.completed_at),
        error_info=run.error_info,
        metadata=public_writer_metadata(run.metadata),
    )


def _conversation_marker_to_response(marker: ConversationMarkerData) -> ConversationMarkerResponse:
    return ConversationMarkerResponse(
        id=marker.id,
        conversation_id=marker.conversation_id,
        user_id=marker.user_id,
        kind=marker.kind,
        state=marker.state,
        source_type=marker.source_type,
        source_id=marker.source_id,
        value=marker.value,
        created_at=as_utc_aware(marker.created_at).isoformat(),
        updated_at=_to_iso(marker.updated_at) or "",
        resolved_at=_to_iso(marker.resolved_at),
    )


def _attention_status_from_active_markers(markers: list[ConversationMarkerData]) -> str | None:
    """Derive attention from the exact active marker set returned to the client."""
    active_kinds = {marker.kind for marker in markers if marker.kind in CONVERSATION_ATTENTION_PRIORITIES}
    return next((kind for kind in CONVERSATION_ATTENTION_PRIORITIES if kind in active_kinds), None)


async def goal_overview_for_snapshot(
    *,
    conversation_id: str,
    snapshot: GoalSnapshot | None,
    user_id: str,
) -> GoalOverviewResponse:
    if snapshot is None:
        return goal_overview_response(
            conversation_id=conversation_id,
            snapshot=None,
            reference_time=None,
            timeline_total=0,
        )

    events, continuations, raw_marker, reference_time = await asyncio.gather(
        GoalService.list_recent_events(snapshot.goal.id, limit=20),
        GoalService.list_continuations(snapshot.goal.id, limit=20),
        ConversationService.get_marker(goal_attention_marker_id(snapshot.goal.id)),
        database_clock.utc_now(),
    )
    timeline_total = events[-1].sequence
    marker = visible_goal_attention_marker(
        raw_marker,
        conversation_id=conversation_id,
        goal_id=snapshot.goal.id,
        user_id=user_id,
    )
    return goal_overview_response(
        conversation_id=conversation_id,
        snapshot=snapshot,
        reference_time=reference_time,
        timeline_total=timeline_total,
        events=events,
        continuations=continuations,
        attention_marker=marker,
    )


# ---------------------------------------------------------------------------
# UI View Builder
# ---------------------------------------------------------------------------


def _build_timeline_from_parts(
    *,
    parts: list[ConversationPartData],
    metrics: list[Any],
    attachments: list[Any] | None = None,
    conversation_metadata: dict[str, Any] | None = None,
    runs: list[ConversationRunData] | None = None,
    memory_recall_viewer_user_id: str | None = None,
    budget_warnings_by_part_id: dict[str, BudgetWarningPayload] | None = None,
    approval_states: list[ApprovalTimelineState] | None = None,
    conversation_origin_type: str | None = None,
    conversation_origin_metadata: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build UI-ready messages from conversation_parts rows.

    Delegates to TimelineBuilder (see app/conversations/timeline_service.py).
    """
    return TimelineBuilder(
        parts,
        metrics,
        attachments,
        conversation_metadata,
        runs,
        memory_recall_viewer_user_id=memory_recall_viewer_user_id,
        budget_warnings_by_part_id=cast(dict[str, JsonObject] | None, budget_warnings_by_part_id),
        approval_states=approval_states,
        conversation_origin_type=conversation_origin_type,
        conversation_origin_metadata=conversation_origin_metadata,
    ).build()


async def _timeline_approval_states(
    conversation_id: str, parts: list[ConversationPartData]
) -> list[ApprovalTimelineState]:
    if not TimelineBuilder.has_approval_requests(parts):
        return []
    return await ArtifactService.list_approval_timeline_states(conversation_id)


def _goal_summary(metadata: Mapping[str, Any]) -> dict[str, Any]:
    goal_id = metadata.get(GOAL_METADATA_ACTIVE_ID_KEY)
    status = metadata.get(GOAL_METADATA_ACTIVE_STATUS_KEY)
    version = metadata.get(GOAL_METADATA_ACTIVE_VERSION_KEY)

    active_goal_id = goal_id if isinstance(goal_id, str) and goal_id else None
    active_goal_status = (
        cast(GoalRunStatus, status) if isinstance(status, str) and status in GOAL_OPEN_STATUSES else None
    )
    active_goal_version = version if isinstance(version, int) and not isinstance(version, bool) else None
    has_active_goal = active_goal_id is not None and active_goal_status is not None

    return {
        "has_active_goal": has_active_goal,
        "active_goal_id": active_goal_id if has_active_goal else None,
        "active_goal_status": active_goal_status if has_active_goal else None,
        "active_goal_version": active_goal_version if has_active_goal else None,
    }


def _conversation_metadata_payload(conversation: Any) -> dict[str, Any]:
    """Return the shared conversation metadata shape used by timeline and stream snapshots."""
    conversation_id = getattr(conversation, "id", None) or getattr(conversation, "conversation_id", None)
    metadata = conversation.metadata if isinstance(conversation.metadata, dict) else {}
    return {
        "id": conversation_id,
        "title": conversation.title,
        "agent_id": conversation.agent_id,
        "owner_user_id": getattr(conversation, "owner_user_id", None),
        "creation_scope": creation_scope_attribution(
            getattr(conversation, "creation_scope", None), getattr(conversation, "scope_partition_key", None)
        ).model_dump(mode="json"),
        "created_at": conversation.created_at.isoformat(),
        "updated_at": conversation.updated_at.isoformat(),
        "is_active": conversation.is_active,
        "metadata": metadata,
        "origin_type": getattr(conversation, "origin_type", None),
        "origin_id": getattr(conversation, "origin_id", None),
        "origin_metadata": getattr(conversation, "origin_metadata", None),
        "last_read_at": _to_iso(getattr(conversation, "last_read_at", None)),
        "last_message_at": _to_iso(getattr(conversation, "last_message_at", None)),
        "has_active_generation": bool(getattr(conversation, "has_active_generation", False)),
        "latest_run_status": getattr(conversation, "latest_run_status", None),
        "message_count": getattr(conversation, "message_count", None),
        "attention_status": getattr(conversation, "attention_status", None),
        "active_goal_attention_since": (
            as_utc_aware(conversation.active_goal_attention_since).isoformat()
            if conversation.active_goal_attention_since is not None
            else None
        ),
        **_goal_summary(metadata),
        "access_level": getattr(conversation, "access_level", None),
    }


def _conversation_summary_payload(conversation: Any) -> dict[str, Any]:
    """Extend canonical metadata, including nullable latest_run_status, with list-only fields."""
    payload = _conversation_metadata_payload(conversation)
    payload["title"] = payload["title"] or "New Conversation"
    payload["feedback_summary"] = {
        "positive": bool(getattr(conversation, "has_positive_feedback", False)),
        "negative": bool(getattr(conversation, "has_negative_feedback", False)),
    }
    return payload


async def _require_conversation_mutation_access(
    conversation_id: str,
    user_id: str,
    *,
    required_access_level: Literal["editor", "owner"],
) -> ConversationData | None:
    await require_conversation_access(
        conversation_id,
        user_id,
        required_access_level=required_access_level,
    )
    conversation = await ConversationService.get_conversation(conversation_id)
    if conversation is None:
        return None
    # Keep the Agent Lab policy owned by its endpoint/service boundary while
    # applying it to generic conversation mutation routes too.

    await agent_lab_sessions.require_writable_agent_lab_conversation(conversation)
    return conversation


def _conversation_grant_response(grant: ConversationGrantData) -> ConversationGrantResponse:
    return ConversationGrantResponse(
        id=grant.id or "",
        conversation_id=grant.conversation_id,
        grantee_type=grant.grantee_type,  # type: ignore[arg-type]
        grantee_id=grant.grantee_id,
        access_level=grant.access_level,  # type: ignore[arg-type]
        grant_source=grant.grant_source,
        granted_by_user_id=grant.granted_by_user_id,
        created_at=(grant.created_at or utc_now_aware()).isoformat(),
        updated_at=(grant.updated_at or grant.created_at or utc_now_aware()).isoformat(),
    )


def _conversation_part_message_response(
    part: ConversationPartData,
    *,
    runs_by_message_id: dict[str, ConversationRunData] | None = None,
) -> ConversationMessageResponse | None:
    """Project a persisted user/assistant text part into the SDK message shape."""
    if not _is_visible_flat_message_part(part):
        return None
    if part.part_type == "user":
        role: Literal["user", "assistant"] = "user"
    elif part.part_type == AGENT_TEXT_PART_TYPE:
        role = "assistant"
    else:
        return None
    timestamp = part.started_at or part.completed_at
    guardrails: dict[str, Any] | None = None
    if role == "user" and runs_by_message_id is not None:
        run = runs_by_message_id.get(part.id)
        if run is not None:
            guardrails = guardrail_review_from_run_metadata(run.metadata)
    elif role == "assistant":
        guardrails = guardrail_review_from_assistant_extra(part.extra_metadata)
    return ConversationMessageResponse(
        id=part.id,
        conversation_id=part.conversation_id,
        role=role,
        content=part.content or "",
        timestamp=_to_iso(timestamp),
        guardrails=guardrails,
    )


def _is_visible_flat_message_part(part: ConversationPartData) -> bool:
    return is_user_visible_part(
        part.part_type,
        parent_call_id=part.parent_call_id,
        extra_metadata=part.extra_metadata,
    )
