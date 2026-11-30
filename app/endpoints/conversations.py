# pyright: reportArgumentType=false
"""
Conversation Endpoints (canonical DB-backed UI view).

Multi-tenant aware: All endpoints require authentication and filter by tenant.
"""

from __future__ import annotations

import asyncio
from bisect import bisect_left
from collections.abc import AsyncGenerator, Awaitable, Callable, Mapping, Sequence
from contextlib import aclosing
from dataclasses import asdict
from datetime import date
import hashlib
import json
import re
import time
from typing import Annotated, Any, Literal, TypeVar, cast

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Path, Query, Request, Security
from fastapi.exceptions import RequestValidationError
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, BeforeValidator, ConfigDict, Field, field_validator, model_validator

from app import agent_lab_sessions
from app.agent_catalog import get_active_agent_catalog_entry, require_main_agent
from app.conversation_access import require_conversation_access
from app.endpoints._artifact_response import ArtifactResponse, artifacts_to_responses
from app.endpoints.cancellation import cancel_active_runs_for_conversation
from app.endpoints.conversation_changes import conversation_change_events, conversation_revision
from app.endpoints.conversation_cursor import (
    conversation_cursor_context,
    decode_conversation_cursor,
    encode_conversation_cursor,
)
from app.endpoints.conversation_read_scope import resolve_conversation_read_visibility
from app.endpoints.decimal_response import canonical_decimal
from app.endpoints.execution_principal import bind_selected_scope_partition, get_execution_principal
from app.endpoints.knowledge_base_scope import bind_knowledge_base_scope_authority
from app.endpoints.principal_guards import (
    MACHINE_CONVERSATIONS_ALL_SCOPE,
    MACHINE_CONVERSATIONS_DEBUG_SCOPE,
    MACHINE_CONVERSATIONS_SCOPE,
    is_tenant_admin_principal,
    principal_has_scope,
    require_tenant_admin_principal,
    require_user_or_scoped_machine_principal,
)
from app.endpoints.shared import (
    CALL_ID_MAX_LENGTH,
    CONVERSATION_ACCESS_MANAGED_GRANT_SOURCES,
    CONVERSATION_ACCESS_SHARE_GRANT_SOURCE,
    CONVERSATION_ACCESS_VISIBILITY_GRANT_SOURCE,
    ORIGIN_METADATA_MAX_BYTES,
    ConversationAccessPolicy,
    _validate_context_refs,
    _validate_json_object,
    _validate_origin_metadata,
    _validate_origin_string,
    conversation_access_policy_to_grants,
    require_conversation_agent_scope,
)
from app.endpoints.sse_event_shapes import (
    CONVERSATION_STREAM_RECOVERY_MODE,
    conversation_stream_complete_event,
    conversation_stream_event,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from app.schemas.conversation_stream import (
    CONVERSATION_LAST_MESSAGE_AT_DESCRIPTION,
    CONVERSATION_STREAM_RESPONSES,
    ConversationMarkerResponse,
    ConversationMetadataResponse,
    ConversationRunResponse,
    ConversationStreamEvent,
)
from app.schemas.goals import (
    GoalActionRequest,
    GoalEventsResponse,
    GoalOverviewResponse,
    GoalStartRequest,
    GoalUpdateRequest,
    goal_event_responses,
    goal_overview_response,
)
from framework.agents.agent import Agent
from framework.artifacts.child_drafts import withhold_artifact_drafts
from framework.cancellation import cancel_call, wait_for_call_inactive
from framework.citations.egress import expand_visible_citation_parts
from framework.context.tool_context import get_knowledge_base_scope
from framework.context_usage import (
    CONTEXT_USAGE_PRIVACY_SCAN_VERSION,
    context_usage_detail_from_metrics,
    context_usage_value_contains_sensitive_data,
    public_context_usage_from_metrics,
)
from framework.conversation_pages import ConversationPageFilters, ConversationPagePosition
from framework.conversation_scope import (
    ConversationCreationScopeAttribution,
    UnrecordedConversationCreationScope,
    creation_scope_attribution,
)
from framework.database import clock as database_clock
from framework.database._conversation_recovery_mixin import ConversationRecoverySource
from framework.database.base import (
    AGENT_LAB_ORIGIN_TYPE,
    AGENT_TEXT_PART_TYPE,
    CONVERSATION_ATTENTION_PRIORITIES,
    CONVERSATION_DIRECT_SHARE_GRANT_SOURCE,
    CONVERSATION_ORIGIN_TYPES,
    CONVERSATION_OWNER_GRANT_SOURCE,
    CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES,
    CONVERSATION_RUN_OPEN_STATUSES,
    CONVERSATION_STREAMING_TEXT_SIGNATURE_FIELD_SEPARATOR,
    CONVERSATION_STREAMING_TEXT_SIGNATURE_ROW_SEPARATOR,
    EXPERIMENT_ORIGIN_TYPE,
    TEAMS_THREAD_ORIGIN_TYPE,
    ConversationData,
    ConversationGrantData,
    ConversationMarkerData,
    ConversationMarkerKind,
    ConversationMarkerState,
    ConversationOriginType,
    ConversationPartData,
    ConversationRunData,
    ConversationRunStatus,
    ConversationTruncationBlocked,
    is_user_visible_part,
    validate_conversation_grant_values,
    validate_conversation_origin_type_filter,
)
from framework.database.connection import get_database
from framework.evals.context import eval_environment_scope
from framework.execution.request_lock import (
    CONVERSATION_TURN_LOCK_MESSAGE,
    RequestLockUnavailable,
    try_acquire_request_lock,
)
from framework.execution.root_turn import RootTurnBusy
from framework.execution.runtime_partition import current_runtime_scope_partition
from framework.goals.budget_context import GOAL_BUDGET_CONTEXT_METADATA_KEY, goal_budget_context_payload
from framework.goals.conversation_markers import goal_attention_marker_id, visible_goal_attention_marker
from framework.goals.feature_policy import GoalFeatureDisabledError, require_goal_feature_enabled
from framework.goals.knowledge_base_context import (
    GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY,
    goal_knowledge_base_scope_payload,
)
from framework.goals.metadata import (
    GOAL_METADATA_ACTIVE_ID_KEY,
    GOAL_METADATA_ACTIVE_STATUS_KEY,
    GOAL_METADATA_ACTIVE_VERSION_KEY,
    validate_goal_metadata_update,
)
from framework.goals.models import GOAL_OPEN_STATUSES, GoalRunStatus, GoalSnapshot
from framework.guardrails.review import (
    guardrail_review_from_assistant_extra,
    guardrail_review_from_run_metadata,
    index_runs_by_message_id,
)
from framework.guardrails.settlement import recover_stale_settlements, run_has_pending_settlement
from framework.identity.display import PrincipalDisplay, load_principal_displays
from framework.identity.principal import parse_canonical_principal_id
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import ApprovalTimelineState
from framework.models.saved_agent_definition import SavedAgentDefinition
from framework.observability.request_debug import DEBUG_CAPTURE_METRIC_KEY
from framework.observability.tracing import tag_span
from framework.security.redaction import redact_text, redact_value
from framework.services.access_control_service import verify_conversation_access
from framework.services.agent_catalog_service import agent_metadata_read_session
from framework.services.agent_lab_conversations import contains_agent_lab_metadata, is_agent_lab_candidate_conversation
from framework.services.artifact_draft_projection import (
    artifact_control_parts_changed,
    load_artifact_privacy_context,
    public_model_messages,
    public_request_snapshot_payload,
    withhold_drafts_from_parts,
)
from framework.services.artifact_service import ArtifactService
from framework.services.budget_warning_service import list_for_viewer as list_budget_warnings_for_viewer
from framework.services.conversation_info_service import get_conversation_info
from framework.services.conversation_root_turn_service import RootTurnAuthorityLost, RootTurnAuthorityUnavailable
from framework.services.conversation_service import ConversationService, is_stale_conversation_run
from framework.services.conversation_stream_signatures import pending_execution_signature
from framework.services.conversation_tail_projection import incremental_tail_parts, tail_scope
from framework.services.conversation_title_generation import (
    generate_title_background as _generate_title_background,
    log_title_generation_error as _log_title_generation_error,
)
from framework.services.conversation_title_store import TITLE_STATE_KEY, TitleState, validate_title_metadata
from framework.services.conversation_trace_service import get_conversation_trace
from framework.services.dataset_service import DatasetUnavailableError, resolve_dataset
from framework.services.execution_contract import PENDING_EXECUTION_STATUSES, is_execution_request_part_type
from framework.services.goal_background_run_guard import GoalBackgroundRunInFlightError
from framework.services.goal_check_now_jobs import GoalCheckNowAlreadyQueuedError, enqueue_goal_check_now
from framework.services.goal_service import (
    ActiveGoalConflictError,
    GoalDeadlineNotFutureError,
    GoalNotFoundError,
    GoalService,
    GoalServiceError,
    GoalVersionConflictError,
)
from framework.services.goal_start_follow_up import (
    create_and_enqueue_goal_start_follow_up,
    create_goal_start_follow_up_run,
    record_goal_start_follow_up_failure,
    run_goal_start_follow_up,
)
from framework.services.llm_parameter_receipts import get_final_saved_agent_definition
from framework.services.llm_request_snapshot_service import get_request_snapshot
from framework.services.response_write_fences import public_writer_metadata
from framework.services.timeline_service import TimelineBuilder
from framework.streaming.capacity import acquire_sse_slot_or_503
from framework.streaming.conversation_stream_notifications import (
    ConversationStreamWakeCursor,
    capture_conversation_stream_wake_cursor,
    wait_for_conversation_stream_change,
)
from framework.streaming.response import SSE_RESPONSE, create_sse_response
from framework.streaming.run_contract import RUN_SSE_MEDIA
from framework.tools.datasets import DatasetColumn
from framework.tools.result_summarizers import cached_result_items
from framework.utils.async_tasks import fire_and_forget
from framework.utils.datetime_utils import as_utc_aware, utc_now_naive
from framework.utils.kwargs_utils import build_call_id

logger = get_logger()
_T = TypeVar("_T")

CONVERSATION_STREAM_DEFAULT_POLL_INTERVAL_SECONDS = 0.5
CONVERSATION_STREAM_RUN_LIMIT = 100
CONVERSATION_GUARDRAIL_REVIEW_RUN_LIMIT = 500
CONTEXT_REF_FILTER_SHORT_MAX_CHARS = 64
CONTEXT_REF_FILTER_ID_MAX_CHARS = 255
CONVERSATION_TITLE_MAX_LENGTH = 255
COMPARE_VARIANT_SETTLE_WAIT_SECONDS = 1.0
COMPARE_VARIANT_SETTLE_POLL_INTERVAL_SECONDS = 0.05


def _context_metadata_redaction_limits(value: Any) -> tuple[int, int, int]:
    """Size redaction bounds to the captured JSON metadata, avoiding false truncation changes."""
    max_depth = 1
    max_items = 1
    max_string = 1
    pending = [(value, 0)]
    while pending:
        current, depth = pending.pop()
        max_depth = max(max_depth, depth + 1)
        if isinstance(current, dict):
            max_items = max(max_items, len(current))
            pending.extend((item, depth + 1) for item in current.values())
        elif isinstance(current, (list, tuple)):
            max_items = max(max_items, len(current))
            pending.extend((item, depth + 1) for item in current)
        elif isinstance(current, str):
            max_string = max(max_string, len(current))
    return max_depth, max_items, max_string


def _context_usage_json_segments(content: str) -> list[Any]:
    values = []
    for segment in content.split("\n\n"):
        if not segment.lstrip().startswith(("{", "[")):
            continue
        try:
            values.append(json.loads(segment))
        except json.JSONDecodeError:
            continue
    return values


def _context_usage_assistant_call_ids(item: dict[str, Any]) -> tuple[list[str], bool]:
    metadata = item["metadata"]
    if "_assistant_tool_call_ids" in metadata:
        call_ids = metadata["_assistant_tool_call_ids"]
        if (
            not isinstance(call_ids, list)
            or any(not isinstance(call_id, str) or not call_id or call_id != call_id.strip() for call_id in call_ids)
            or len(call_ids) != len(set(call_ids))
        ):
            return [], True
        return call_ids, False
    if metadata.get("_privacy_scan_version") == CONTEXT_USAGE_PRIVACY_SCAN_VERSION:
        return [], False

    call_ids: list[str] = []
    for value in _context_usage_json_segments(item["content"]):
        if not isinstance(value, list) or not any(
            isinstance(call, dict) and ("function" in call or call.get("type") == "function") for call in value
        ):
            continue
        for call in value:
            call_id = call.get("id") if isinstance(call, dict) else None
            if not isinstance(call_id, str) or not call_id or call_id != call_id.strip() or call_id in call_ids:
                return call_ids, True
            call_ids.append(call_id)
    return call_ids, False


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


async def get_conversation_principal(
    current_principal: AuthenticatedPrincipal = Security(
        get_current_principal,
        scopes=[MACHINE_CONVERSATIONS_SCOPE],
    ),
) -> AuthenticatedPrincipal:
    """Authenticate user-owned conversation APIs, including scoped M2M delegated-user calls."""
    _require_conversation_api_access(current_principal)
    return current_principal


def _require_conversation_api_access(current_principal: AuthenticatedPrincipal) -> None:
    require_user_or_scoped_machine_principal(
        current_principal,
        required_scope=MACHINE_CONVERSATIONS_SCOPE,
        detail="Machine principals require the 'agentflow:conversations' scope for conversation APIs.",
    )


async def _require_tenant_scope_conversation_access(current_user: AuthenticatedPrincipal) -> None:
    detail = f"Listing conversations across users requires {MACHINE_CONVERSATIONS_ALL_SCOPE} or tenant admin scope."
    if principal_has_scope(current_user, MACHINE_CONVERSATIONS_ALL_SCOPE):
        return
    if await is_tenant_admin_principal(current_user, detail=detail):
        return
    raise HTTPException(status_code=403, detail=detail)


async def get_conversation_debug_principal(
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AuthenticatedPrincipal:
    detail = f"Conversation LLM debug output requires {MACHINE_CONVERSATIONS_DEBUG_SCOPE} or tenant admin scope."
    if principal_has_scope(current_user, MACHINE_CONVERSATIONS_DEBUG_SCOPE):
        return current_user
    if await is_tenant_admin_principal(current_user, detail=detail):
        return current_user
    raise HTTPException(status_code=403, detail=detail)


def _validate_context_ref_filter_value(
    *,
    query_param_name: str,
    value: str | None,
    max_chars: int,
) -> str | None:
    if value is None:
        return None
    if not value:
        raise HTTPException(status_code=400, detail=f"{query_param_name} cannot be empty.")
    if value != value.strip():
        raise HTTPException(
            status_code=400,
            detail=f"{query_param_name} cannot include leading or trailing whitespace.",
        )
    if len(value) > max_chars:
        raise HTTPException(status_code=400, detail=f"{query_param_name} is too long.")
    return value


async def _reject_unknown_agent_filter_first(agent_id: str | None) -> None:
    """Keep the agent filter's error ahead of a later filter-validation error.

    The agent filter is validated on the read lease, after the lease-free checks. A request
    that also fails one of those checks still reports its unknown agent first, as it did when
    the agent was validated up front; only that already-failing request pays this lookup.
    """
    if agent_id is not None:
        await get_active_agent_catalog_entry(agent_id)


def _conversation_context_ref_filter(
    *,
    ref_system: str | None,
    ref_type: str | None,
    ref_id: str | None,
    relationship: str | None,
) -> dict[str, str] | None:
    validated_ref_system = _validate_context_ref_filter_value(
        query_param_name="context_ref_system",
        value=ref_system,
        max_chars=CONTEXT_REF_FILTER_SHORT_MAX_CHARS,
    )
    validated_ref_type = _validate_context_ref_filter_value(
        query_param_name="context_ref_type",
        value=ref_type,
        max_chars=CONTEXT_REF_FILTER_SHORT_MAX_CHARS,
    )
    validated_ref_id = _validate_context_ref_filter_value(
        query_param_name="context_ref_id",
        value=ref_id,
        max_chars=CONTEXT_REF_FILTER_ID_MAX_CHARS,
    )
    validated_relationship = _validate_context_ref_filter_value(
        query_param_name="context_ref_relationship",
        value=relationship,
        max_chars=CONTEXT_REF_FILTER_SHORT_MAX_CHARS,
    )
    if (
        validated_ref_system is None
        and validated_ref_type is None
        and validated_ref_id is None
        and validated_relationship is None
    ):
        return None

    if validated_ref_system is None or validated_ref_type is None or validated_ref_id is None:
        raise HTTPException(
            status_code=400,
            detail="context_ref_system, context_ref_type, and context_ref_id must be provided together.",
        )

    context_ref_filter = {
        "ref_system": validated_ref_system,
        "ref_type": validated_ref_type,
        "ref_id": validated_ref_id,
    }
    if validated_relationship is not None:
        context_ref_filter["relationship"] = validated_relationship
    return context_ref_filter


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
    def validate_metadata(cls, v: dict[str, Any] | None, info):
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
    def validate_context_refs(cls, v: list[dict[str, Any]] | None):
        return _validate_context_refs(v)

    @field_validator("agent_id")
    @classmethod
    def validate_agent_id(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not value or value != value.strip():
            raise ValueError("'agent_id' must be a non-empty canonical id")
        return value


async def _conversation_agent_id_or_default(agent_id: str | None) -> str:
    """Return a canonical DB agent id for conversation persistence."""
    if agent_id is not None:
        await get_active_agent_catalog_entry(agent_id)
        return agent_id

    agent = await require_main_agent()
    default_agent_id = getattr(agent, "_db_agent_id", None)
    if not isinstance(default_agent_id, str) or not default_agent_id or default_agent_id != default_agent_id.strip():
        raise HTTPException(
            status_code=503,
            detail="MainAgent database id must be available before conversation persistence.",
        )
    return default_agent_id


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
    offset: int


class ConversationMarkerListResponse(BaseModel):
    """Response body for listing conversation markers."""

    markers: list[ConversationMarkerResponse]
    total: int
    limit: int
    offset: int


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
        from framework.models.child_notice import CHILD_NOTICE_RESULT_KEY
        from framework.services.child_notice_receipts import CHILD_NOTICE_RECEIPT_KEY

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
    offset: int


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


async def _goal_overview_for_snapshot(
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
        database_clock.utc_now_naive(),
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
    budget_warnings_by_part_id: dict[str, dict[str, Any]] | None = None,
    approval_states: list[ApprovalTimelineState] | None = None,
    conversation_origin_type: str | None = None,
    conversation_origin_metadata: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build UI-ready messages from conversation_parts rows.

    Delegates to TimelineBuilder (see framework/services/timeline_service.py).
    """
    return TimelineBuilder(
        parts,
        metrics,
        attachments,
        conversation_metadata,
        runs,
        memory_recall_viewer_user_id=memory_recall_viewer_user_id,
        budget_warnings_by_part_id=budget_warnings_by_part_id,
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


def _validate_owner_user_id_filter(owner_user_id: str | None) -> str | None:
    if owner_user_id is None:
        return None
    try:
        return parse_canonical_principal_id(owner_user_id).user_id
    except ValueError as exc:
        raise HTTPException(status_code=400, detail="owner_user_id must be a canonical principal ID") from exc


def _validate_owner_user_ids_filter(owner_user_ids: str | None) -> list[str] | None:
    if owner_user_ids is None:
        return None
    values = [value.strip() for value in owner_user_ids.split(",")]
    if not values or any(not value for value in values):
        raise HTTPException(status_code=400, detail="owner_user_ids must contain canonical principal IDs")
    try:
        for value in values:
            parse_canonical_principal_id(value)
    except ValueError as exc:
        raise HTTPException(
            status_code=400,
            detail="owner_user_ids must contain canonical principal IDs",
        ) from exc
    return values


def _conversation_grant_response(grant: ConversationGrantData) -> ConversationGrantResponse:
    return ConversationGrantResponse(
        id=grant.id or "",
        conversation_id=grant.conversation_id,
        grantee_type=grant.grantee_type,  # type: ignore[arg-type]
        grantee_id=grant.grantee_id,
        access_level=grant.access_level,  # type: ignore[arg-type]
        grant_source=grant.grant_source,
        granted_by_user_id=grant.granted_by_user_id,
        created_at=(grant.created_at or utc_now_naive()).isoformat(),
        updated_at=(grant.updated_at or grant.created_at or utc_now_naive()).isoformat(),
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


def _is_streaming_conversation_part(part: ConversationPartData) -> bool:
    # Only assistant transcript rows should keep the stream open while
    # checkpointed text is still landing.
    if part.part_type != AGENT_TEXT_PART_TYPE:
        return False
    extra = part.extra_metadata
    return part.status == "streaming" or extra.get("stream_state") == "streaming"


def _is_pending_execution_part(part: ConversationPartData) -> bool:
    return is_execution_request_part_type(part.part_type) and part.status in PENDING_EXECUTION_STATUSES


_RUN_SIGNATURE_VOLATILE_FIELDS = frozenset({"updated_at"})
_CONVERSATION_STREAM_CHANGE_STATE_CURSOR_KEYS = frozenset(
    {
        "max_seq",
        "part_count",
        "parts_latest_time",
        "run_count",
        "marker_count",
        "conversation_updated_at",
        "run_statuses",
        "run_signatures",
        "active_run_ids",
        "streaming_text_count",
        "streaming_text_signature",
        "pending_execution_count",
        "pending_execution_signature",
        "pending_collaboration",
        "marker_signatures",
        "budget_warning_signatures",
        "conversation_replay_version",
    }
)


def _conversation_snapshot_signature(snapshot: dict[str, Any]) -> str:
    """Stable signature for change detection between persisted snapshots.

    Excludes ``updated_at`` from each run payload so routine lifecycle
    freshness updates do not flip the signature when no user-visible state
    has changed. The full snapshot (with timestamps) still flows to clients
    via the SSE payload.
    """
    runs_signature = [
        {k: v for k, v in run.items() if k not in _RUN_SIGNATURE_VOLATILE_FIELDS} for run in snapshot.get("runs", [])
    ]
    signature_view = {**_public_conversation_stream_snapshot(snapshot), "runs": runs_signature}
    signature_view["_public_parts"] = [
        _public_conversation_stream_part_delta(part) for part in snapshot.get("_parts", [])
    ]
    return json.dumps(signature_view, default=str, separators=(",", ":"), sort_keys=True)


def _conversation_run_change_signature(run: ConversationRunData) -> dict[str, Any]:
    payload = conversation_run_to_response(run).model_dump()
    return {k: v for k, v in payload.items() if k not in _RUN_SIGNATURE_VOLATILE_FIELDS}


def _conversation_stream_change_signature(change_state: dict[str, Any]) -> str:
    signature_state = {key: value for key, value in change_state.items() if not key.startswith("_")}
    return json.dumps(signature_state, default=str, separators=(",", ":"), sort_keys=True)


async def _ready_result(value: _T) -> _T:
    return value


def _unwrap_gathered_result(value: _T | BaseException) -> _T:
    if isinstance(value, BaseException):
        raise value
    return value


def _streaming_text_signature(parts: list[Any]) -> str | None:
    signature_parts = []
    for part in sorted(parts, key=lambda item: (item.seq, item.id)):
        if not _is_streaming_conversation_part(part):
            continue
        extra = part.extra_metadata
        content_digest = hashlib.md5((part.content or "").encode("utf-8"), usedforsecurity=False).hexdigest()
        signature_parts.append(
            CONVERSATION_STREAMING_TEXT_SIGNATURE_FIELD_SEPARATOR.join(
                [
                    part.id,
                    str(part.seq),
                    part.status or "",
                    str(extra.get("stream_state") or ""),
                    str(len((part.content or "").encode("utf-8"))),
                    content_digest,
                ]
            )
        )
    if not signature_parts:
        return None
    signature_payload = CONVERSATION_STREAMING_TEXT_SIGNATURE_ROW_SEPARATOR.join(signature_parts)
    return hashlib.md5(signature_payload.encode("utf-8"), usedforsecurity=False).hexdigest()


def _conversation_stream_change_state_from_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    cursor = snapshot.get("cursor", {})
    return {
        "is_active": bool(snapshot.get("is_active")),
        "cursor": {key: cursor.get(key) for key in _CONVERSATION_STREAM_CHANGE_STATE_CURSOR_KEYS},
    }


async def _list_conversation_stream_runs(
    conversation_id: str,
) -> tuple[list[ConversationRunData], list[ConversationRunData]]:
    """Return recent runs for display plus every currently active run."""
    recent_runs, active_status_runs = await asyncio.gather(
        ConversationService.list_runs(conversation_id, limit=CONVERSATION_STREAM_RUN_LIMIT),
        ConversationService.list_runs(
            conversation_id,
            statuses=tuple(CONVERSATION_RUN_OPEN_STATUSES),
            # This batched query replaces one query per open status; keep the same effective cap.
            limit=CONVERSATION_STREAM_RUN_LIMIT * len(CONVERSATION_RUN_OPEN_STATUSES),
        ),
    )
    stale_runs = [run for run in active_status_runs if is_stale_conversation_run(run)]
    if stale_runs:
        stale_results = await asyncio.gather(
            *(_mark_conversation_run_stale(run) for run in stale_runs),
            return_exceptions=True,
        )
        for run, result in zip(stale_runs, stale_results, strict=True):
            if isinstance(result, Exception):
                logger.warning(
                    f"Failed to mark stale conversation run {run.id}",
                    data={"conversation_id": conversation_id, "run_id": run.id, "error": str(result)},
                )
        recent_runs, active_status_runs = await asyncio.gather(
            ConversationService.list_runs(conversation_id, limit=CONVERSATION_STREAM_RUN_LIMIT),
            ConversationService.list_runs(
                conversation_id,
                statuses=tuple(CONVERSATION_RUN_OPEN_STATUSES),
                limit=CONVERSATION_STREAM_RUN_LIMIT * len(CONVERSATION_RUN_OPEN_STATUSES),
            ),
        )
    all_runs_by_id = {run.id: run for run in (*recent_runs, *active_status_runs)}
    recovered_pending = await recover_stale_settlements(all_runs_by_id.values())
    if recovered_pending:
        recent_runs, active_status_runs = await asyncio.gather(
            ConversationService.list_runs(conversation_id, limit=CONVERSATION_STREAM_RUN_LIMIT),
            ConversationService.list_runs(
                conversation_id,
                statuses=tuple(CONVERSATION_RUN_OPEN_STATUSES),
                limit=CONVERSATION_STREAM_RUN_LIMIT * len(CONVERSATION_RUN_OPEN_STATUSES),
            ),
        )
    active_runs: list[ConversationRunData] = []
    active_ids: set[str] = set()
    for run in active_status_runs:
        if run.id not in active_ids:
            active_ids.add(run.id)
            active_runs.append(run)

    displayed_ids = {run.id for run in recent_runs}
    return recent_runs + [run for run in active_runs if run.id not in displayed_ids], active_runs


async def _mark_conversation_run_stale(run: ConversationRunData) -> None:
    await ConversationService.reap_orphaned_run(run)


async def _build_conversation_stream_change_state(conversation_id: str, user_id: str) -> dict[str, Any]:
    """Build the lightweight state used to decide whether a full stream snapshot changed."""
    conversation = await ConversationService.get_conversation(conversation_id)
    if not conversation:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")

    db = await get_database()
    parts_stats, run_result, markers = await asyncio.gather(
        db.get_conversation_parts_stats(conversation_id),
        _list_conversation_stream_runs(conversation_id),
        ConversationService.list_markers(
            conversation_id,
            user_id=user_id,
            state="active",
            limit=None,
        ),
    )
    budget_warnings = await list_budget_warnings_for_viewer(conversation_id, user_id)
    runs, active_runs = run_result
    active_run_ids = [run.id for run in active_runs]
    pending_execution_count = parts_stats.get("pending_execution_count") or 0
    is_active = (
        bool(active_runs)
        or bool(pending_execution_count)
        or bool(parts_stats["pending_collaboration"])
        or any(run_has_pending_settlement(run) for run in runs)
        or (not runs and bool(parts_stats.get("streaming_text_count")))
    )

    return {
        "is_active": is_active,
        "_conversation": conversation,
        "_run_result": run_result,
        "_markers": markers,
        "cursor": {
            "max_seq": parts_stats.get("max_seq") or 0,
            "part_count": parts_stats.get("total") or 0,
            "parts_latest_time": _to_iso(parts_stats.get("latest_time")),
            "run_count": len(runs),
            "marker_count": len(markers),
            "conversation_updated_at": _to_iso(conversation.updated_at),
            "run_statuses": {run.id: run.status for run in runs},
            "run_signatures": [_conversation_run_change_signature(run) for run in runs],
            "active_run_ids": active_run_ids,
            "streaming_text_count": parts_stats.get("streaming_text_count") or 0,
            "streaming_text_signature": parts_stats.get("streaming_text_signature"),
            "pending_execution_count": pending_execution_count,
            "pending_execution_signature": parts_stats.get("pending_execution_signature"),
            "pending_collaboration": bool(parts_stats["pending_collaboration"]),
            "marker_signatures": [_conversation_marker_to_response(marker).model_dump() for marker in markers],
            "conversation_replay_version": int(getattr(conversation, "replay_version", 0) or 0),
            "budget_warning_signatures": budget_warnings,
        },
    }


async def _build_conversation_stream_snapshot(
    conversation_id: str,
    user_id: str,
    *,
    conversation: ConversationData | None = None,
    budget_warnings: dict[str, dict[str, Any]] | None = None,
    run_result: tuple[list[ConversationRunData], list[ConversationRunData]] | None = None,
    markers: list[ConversationMarkerData] | None = None,
    pending_collaboration: bool | None = None,
    recovery_source: ConversationRecoverySource | None = None,
    previous_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a durable, UI-ready snapshot for stream resume/reconnect clients."""
    if conversation is None:
        conversation = await ConversationService.get_conversation(conversation_id)
    if not conversation:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")

    db = await get_database()
    preceding_source = recovery_source
    recovery_source = await db.get_conversation_recovery_source(conversation_id, preceding_source)
    preceding_controls = (
        previous_snapshot.get("_projection_controls")
        if (
            previous_snapshot is not None
            and previous_snapshot.get("_recovery_source") is preceding_source
            and preceding_source is not None
        )
        else None
    )
    reusable_artifact_controls = (
        preceding_controls
        if (
            preceding_controls is not None
            and preceding_source is not None
            and preceding_controls["viewer"] == user_id
            and not recovery_source.changed_artifact_ids
            and not artifact_control_parts_changed(
                recovery_source.parts, preceding_source.parts, recovery_source.changed_part_ids
            )
        )
        else None
    )
    if pending_collaboration is None:
        pending_collaboration = await db.has_pending_root_wake(conversation_id)
    run_result_source: Awaitable[tuple[list[ConversationRunData], list[ConversationRunData]]]
    if run_result is None:
        run_result_source = _list_conversation_stream_runs(conversation_id)
    else:
        run_result_source = _ready_result(run_result)
    marker_source = (
        ConversationService.list_markers(
            conversation_id,
            user_id=user_id,
            state="active",
            limit=None,
        )
        if markers is None
        else _ready_result(markers)
    )

    (
        (metrics_result, attachments_result, parts_result, run_result_value, markers_result, timeline_runs_result),
        (budget_warnings_result, draft_ids_result),
    ) = await asyncio.gather(
        asyncio.gather(
            _ready_result(sorted(recovery_source.metrics.values(), key=lambda metric: (metric.timestamp, metric.id))),
            db.get_conversation_attachments(conversation_id),
            _ready_result(recovery_source.hydrated_parts),
            run_result_source,
            marker_source,
            _ready_result(sorted(recovery_source.runs.values(), key=lambda run: run.updated_at, reverse=True)),
            return_exceptions=True,
        ),
        asyncio.gather(
            list_budget_warnings_for_viewer(conversation_id, user_id)
            if budget_warnings is None
            else _ready_result(budget_warnings),
            _ready_result(reusable_artifact_controls["privacy"])
            if reusable_artifact_controls is not None
            else load_artifact_privacy_context(conversation_id),
            return_exceptions=True,
        ),
    )
    metrics = _unwrap_gathered_result(metrics_result)
    attachments = _unwrap_gathered_result(attachments_result)
    artifact_privacy = _unwrap_gathered_result(draft_ids_result)
    raw_parts = _unwrap_gathered_result(parts_result)
    run_result = _unwrap_gathered_result(run_result_value)
    markers = _unwrap_gathered_result(markers_result)
    budget_warnings = _unwrap_gathered_result(budget_warnings_result)
    timeline_runs = _unwrap_gathered_result(timeline_runs_result)
    approvals = (
        reusable_artifact_controls["approvals"]
        if reusable_artifact_controls is not None
        else await _timeline_approval_states(conversation_id, raw_parts)
    )
    controls = {
        "viewer": user_id,
        "conversation_metadata": conversation.metadata,
        "privacy": artifact_privacy,
        "attachments": attachments,
        "runs": [_conversation_run_change_signature(run) for run in timeline_runs],
        "approvals": approvals,
        "warnings": budget_warnings,
    }
    selected_parts = incremental_tail_parts(recovery_source, previous_snapshot, controls)
    incremental = selected_parts is not None
    if selected_parts is None:
        selected_parts = raw_parts
    projected = withhold_drafts_from_parts(selected_parts, artifact_privacy)
    projected = await expand_visible_citation_parts(projected, surface="conversation_stream")
    selected_ids = {part.id for part in projected}
    selected_calls = {part.call_id for part in projected}
    messages = _build_timeline_from_parts(
        parts=projected,
        metrics=[metric for metric in metrics if metric.call_id in selected_calls] if incremental else metrics,
        attachments=[attachment for attachment in attachments if attachment.part_id in selected_ids]
        if incremental
        else attachments,
        conversation_metadata=conversation.metadata,
        conversation_origin_type=conversation.origin_type,
        conversation_origin_metadata=conversation.origin_metadata,
        runs=timeline_runs,
        memory_recall_viewer_user_id=user_id,
        budget_warnings_by_part_id=budget_warnings,
        approval_states=approvals,
    )
    projected_by_id = {part.id: part for part in projected}
    part_payloads = [_conversation_stream_part_payload(part) for part in projected]
    if incremental:
        assert previous_snapshot is not None
        scope_seq = previous_snapshot["_tail_scope"][1]
        prefix_parts = previous_snapshot["_parts"]
        prefix_end = bisect_left(prefix_parts, scope_seq, key=lambda part: part["seq"])
        part_payloads = prefix_parts[:prefix_end] + part_payloads
        messages = [message for message in previous_snapshot["messages"] if message["seq"] < scope_seq] + messages
        projected_by_id = {
            key: part for key, part in previous_snapshot["_projection_parts"].items() if part.seq < scope_seq
        } | projected_by_id
    parts = [projected_by_id[part.id] for part in raw_parts]
    attention_status = _attention_status_from_active_markers(markers)
    runs, active_runs = run_result

    streaming_parts = [part for part in parts if _is_streaming_conversation_part(part)]
    pending_execution_parts = [part for part in parts if _is_pending_execution_part(part)]
    # Historical conversations may have a durable streaming assistant row but no
    # conversation_runs row. Prefer runs when they exist so a stale streaming part
    # from a terminal run does not hold the reconnect stream open forever.
    is_active = (
        bool(active_runs)
        or bool(pending_execution_parts)
        or pending_collaboration
        or any(run_has_pending_settlement(run) for run in runs)
        or (not runs and bool(streaming_parts))
    )
    max_seq = max((part.seq for part in parts), default=0)
    parts_latest_time = max((part.started_at for part in parts if part.started_at), default=None)

    run_payloads = [conversation_run_to_response(run).model_dump() for run in runs]
    marker_payloads = [_conversation_marker_to_response(marker).model_dump() for marker in markers]
    active_run_ids = [run.id for run in active_runs]
    streaming_part_ids = [part.id for part in streaming_parts]
    pending_execution_part_ids = [part.id for part in pending_execution_parts]
    conversation_payload = _conversation_metadata_payload(conversation)
    conversation_payload["has_active_generation"] = any(
        run.status in CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES for run in runs
    )
    conversation_payload["attention_status"] = attention_status

    result = {
        "conversation": conversation_payload,
        "messages": messages,
        "_projection_controls": controls,
        "_projection_parts": projected_by_id,
        "_tail_scope": tail_scope(raw_parts),
        "_recovery_source": recovery_source,
        "_parts": part_payloads,
        "runs": run_payloads,
        "markers": marker_payloads,
        "is_active": is_active,
        "active_run_ids": active_run_ids,
        "cursor": {
            "max_seq": max_seq,
            "part_count": len(parts),
            "parts_latest_time": _to_iso(parts_latest_time),
            "run_count": len(runs),
            "marker_count": len(markers),
            "conversation_updated_at": _to_iso(conversation.updated_at),
            "run_statuses": {run.id: run.status for run in runs},
            "run_signatures": [_conversation_run_change_signature(run) for run in runs],
            "active_run_ids": active_run_ids,
            "streaming_part_ids": streaming_part_ids,
            "streaming_text_count": len(streaming_parts),
            "streaming_text_signature": _streaming_text_signature(streaming_parts),
            "pending_execution_part_ids": pending_execution_part_ids,
            "pending_execution_count": len(pending_execution_parts),
            "pending_execution_signature": pending_execution_signature(pending_execution_parts),
            "pending_collaboration": pending_collaboration,
            "marker_signatures": marker_payloads,
            "conversation_replay_version": int(getattr(conversation, "replay_version", 0) or 0),
            "budget_warning_signatures": budget_warnings,
        },
    }

    if incremental:
        assert previous_snapshot is not None
        result["_delta_base_id"] = id(previous_snapshot)
        scope_seq = previous_snapshot["_tail_scope"][1]

        def tail_view(value: dict[str, Any]) -> dict[str, Any]:
            return {
                **value,
                "messages": [message for message in value["messages"] if message["seq"] >= scope_seq],
                "_parts": [part for part in value["_parts"] if part["seq"] >= scope_seq],
            }

        result["_delta"] = _conversation_stream_delta(tail_view(previous_snapshot), tail_view(result))

    return result


def _conversation_stream_cursor_fingerprint(cursor: dict[str, Any]) -> str:
    encoded = json.dumps(cursor, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()[:12]


def _conversation_stream_sse_id(
    conversation_id: str,
    cursor: dict[str, Any],
) -> str:
    max_seq = int(cursor.get("max_seq") or 0)
    replay_version = int(cursor.get("conversation_replay_version") or 0)
    state = _conversation_stream_cursor_fingerprint(cursor)
    return f"conversation:{conversation_id}:seq:{max_seq}:replay:{replay_version}:state:{state}"


def _conversation_stream_part_payload(part: ConversationPartData) -> dict[str, Any]:
    """Build the compact internal part view used for stream delta detection."""
    return {
        "id": part.id,
        "conversation_id": part.conversation_id,
        "part_type": part.part_type,
        "seq": part.seq,
        "content": part.content,
        "enrichment_data": part.enrichment_data,
        "call_id": part.call_id,
        "parent_call_id": part.parent_call_id,
        "root_call_id": part.root_call_id,
        "tool_name": part.tool_name,
        "error_info": part.error_info,
        "status": part.status,
        "started_at": _to_iso(part.started_at),
        "completed_at": _to_iso(part.completed_at),
        "duration_ms": part.duration_ms,
        "replaced_at": _to_iso(part.replaced_at),
        "display_metadata": part.display_metadata,
        "extra_metadata": part.extra_metadata,
        "feedback": part.feedback,
        "feedback_updated_at": _to_iso(part.feedback_updated_at),
    }


def _conversation_stream_cursor_seq(cursor: Any, *, conversation_id: str | None = None) -> int | None:
    # Use `str.isdecimal()` rather than `str.isdigit()`. `isdigit()` returns
    # True for Unicode superscripts like "²"/"³" that `int()` cannot parse,
    # so a malformed cursor would slip past the guard and raise
    # `ValueError` inside the lazily-evaluated SSE generator — by then the
    # `StreamingResponse` has already been returned, so the exception
    # escapes the endpoint's try/except and tears the stream down
    # mid-flight. `isdecimal()` only matches characters `int()` accepts.
    if not isinstance(cursor, str) or not cursor:
        return None
    if cursor != cursor.strip():
        return None
    parts = cursor.split(":")
    if (
        len(parts) not in (8, 9)
        or parts[0] != "conversation"
        or not parts[1]
        or parts[2] != "seq"
        or parts[4] != "replay"
        or not parts[5].isdecimal()
    ):
        return None
    if len(parts) >= 8 and (parts[6] != "state" or not parts[7]):
        return None
    if len(parts) == 9 and parts[8] != "complete":
        return None
    if conversation_id is not None and parts[1] != conversation_id:
        return None
    seq_candidate = parts[3]
    return int(seq_candidate) if seq_candidate.isdecimal() else None


def _validate_conversation_stream_resume_cursor(cursor: str, *, conversation_id: str) -> int:
    seq = _conversation_stream_cursor_seq(cursor, conversation_id=conversation_id)
    if seq is None:
        raise HTTPException(status_code=400, detail="Invalid conversation stream cursor")
    return seq


def _exact_non_empty_string(value: Any) -> str | None:
    return value if isinstance(value, str) and value and value == value.strip() else None


def _public_conversation_stream_snapshot(snapshot: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in snapshot.items() if not key.startswith("_")}


def _public_conversation_stream_part_delta(part: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": part["id"],
        "part_type": part["part_type"],
        "seq": part["seq"],
        "status": part["status"],
        "feedback": part["feedback"],
        "feedback_updated_at": part["feedback_updated_at"],
    }


def _conversation_stream_delta(previous_snapshot: dict[str, Any], snapshot: dict[str, Any]) -> dict[str, Any]:
    if snapshot.get("_delta_base_id") == id(previous_snapshot):
        return snapshot["_delta"]
    previous_parts = {part["id"]: _public_conversation_stream_part_delta(part) for part in previous_snapshot["_parts"]}
    current_parts = [_public_conversation_stream_part_delta(part) for part in snapshot["_parts"]]
    changed_parts = [part for part in current_parts if previous_parts.get(part["id"]) != part]
    current_part_ids = {part["id"] for part in current_parts}

    previous_messages = {message["id"]: message for message in previous_snapshot["messages"]}
    current_messages = snapshot["messages"]
    changed_messages = [message for message in current_messages if previous_messages.get(message["id"]) != message]
    current_message_ids = {message["id"] for message in current_messages}

    return {
        "conversation": snapshot["conversation"],
        "messages": changed_messages,
        "removed_message_ids": sorted(set(previous_messages) - current_message_ids),
        "changed_parts": changed_parts,
        "removed_part_ids": sorted(set(previous_parts) - current_part_ids),
        "runs": snapshot["runs"],
        "markers": snapshot["markers"],
        "is_active": snapshot["is_active"],
        "active_run_ids": snapshot["active_run_ids"],
        "cursor": snapshot["cursor"],
    }


def _conversation_stream_snapshot_or_update_event(
    event_type: Literal["conversation_snapshot", "conversation_update"],
    conversation_id: str,
    snapshot: dict[str, Any],
    *,
    previous_snapshot: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cursor = snapshot["cursor"]
    max_seq = cursor["max_seq"]
    event_id = _conversation_stream_sse_id(conversation_id, cursor)
    if event_type == "conversation_snapshot":
        return conversation_stream_event(
            event_type=event_type,
            conversation_id=conversation_id,
            event_id=event_id,
            seq=max_seq,
            content=_public_conversation_stream_snapshot(snapshot),
        )
    if previous_snapshot is None:
        raise ValueError("conversation_update events require a previous snapshot")

    delta = _conversation_stream_delta(previous_snapshot, snapshot)
    return conversation_stream_event(
        event_type=event_type,
        conversation_id=conversation_id,
        event_id=event_id,
        seq=max_seq,
        content={
            "conversation_id": conversation_id,
            "cursor": snapshot["cursor"],
            "delta": delta,
        },
    )


async def _wait_for_conversation_stream_change(
    wake_cursor: ConversationStreamWakeCursor,
    *,
    poll_interval: float,
) -> None:
    if poll_interval <= 0:
        await asyncio.sleep(0)
        return
    try:
        await wait_for_conversation_stream_change(wake_cursor, timeout_seconds=poll_interval)
    except asyncio.TimeoutError:
        return


async def _conversation_stream_events(
    conversation_id: str,
    user_id: str,
    *,
    tenant_id: str | None = None,
    poll_interval: float,
    watch_goal: bool = False,
    initial_snapshot: dict[str, Any] | None = None,
    resume_cursor: str | None = None,
    resume_seq: int | None = None,
) -> AsyncGenerator[dict[str, Any], None]:
    """Yield initial and changed durable conversation snapshots until idle.

    Resume cursors do not trigger partial event replay. This stream is a
    durable snapshot recovery contract: reconnecting clients send either the
    browser's ``Last-Event-ID`` or a ``cursor`` query value, and the first event
    is still the current full snapshot so clients can replace local state.
    """
    last_snapshot_signature: str | None = None
    last_change_state_signature: str | None = None
    last_change_token: dict[str, Any] | None = None
    last_emitted_snapshot: dict[str, Any] | None = None
    snapshot = initial_snapshot
    if resume_cursor is not None:
        cursor_seq = _validate_conversation_stream_resume_cursor(resume_cursor, conversation_id=conversation_id)
        if resume_seq is None:
            resume_seq = cursor_seq
        elif resume_seq != cursor_seq:
            raise HTTPException(status_code=400, detail="Conversation stream cursor sequence mismatch")

    # This stream is the reconnect path for a detached run whose originating
    # SSE has closed. While it is connected it is a subscriber for that run,
    # so report presence to the run's idle watchdog: reconnecting within the
    # idle window keeps the run alive. Presence is recorded in the shared
    # cross-worker store, so this keeps the run alive even when it is consumed
    # on a different API worker. Lazy import — the module-level edge is
    # execution.py -> conversations.py. Attach to every in-flight run's
    # root_call_id; presence for a non-detached run id is a harmless no-op.
    from app.endpoints.detached_stream import (
        detached_run_subscriber_attached,
        detached_run_subscriber_detached,
        detached_run_subscriber_refresh,
    )

    seen_root_call_ids: set[str] = set()
    # Only ids we actually attached (token captured) are detached on close, so
    # an attach that raised never decrements another subscriber's presence.
    attached_subscribers: list[tuple[str, str]] = []
    failed_attach_root_call_ids: list[str] = []
    in_flight_runs = await ConversationService.list_runs(
        conversation_id,
        statuses=tuple(CONVERSATION_RUN_IN_FLIGHT_AGENT_STATUSES),
    )
    for run in in_flight_runs:
        root_call_id = _exact_non_empty_string(run.root_call_id)
        if root_call_id is None or root_call_id in seen_root_call_ids:
            continue
        seen_root_call_ids.add(root_call_id)
        try:
            subscriber_token = await detached_run_subscriber_attached(root_call_id)
        except Exception as exc:  # noqa: BLE001 - recovery should still stream the current snapshot.
            logger.warning(f"Conversation stream subscriber attach failed for root call {root_call_id}: {exc}")
            failed_attach_root_call_ids.append(root_call_id)
            continue
        attached_subscribers.append((root_call_id, subscriber_token))

    try:
        db = None
        while True:
            # Re-anchor presence each iteration so a watch that outlives the
            # hard-ceiling TTL is not evicted mid-stream and its run wrongly
            # exposed to idle-cancel. Best-effort: a refresh blip must not break
            # the recovery stream.
            for root_call_id, subscriber_token in attached_subscribers:
                try:
                    await detached_run_subscriber_refresh(root_call_id, subscriber_token)
                except Exception as exc:  # noqa: BLE001 - presence refresh is best-effort.
                    logger.warning(f"Conversation stream subscriber refresh failed for root call {root_call_id}: {exc}")
            wake_cursor = await capture_conversation_stream_wake_cursor(conversation_id, tenant_id=tenant_id)
            if snapshot is None:
                if db is None:
                    db = await get_database()
                previous_source = (
                    last_emitted_snapshot.get("_recovery_source") if last_emitted_snapshot is not None else None
                )
                change_token = await db.get_conversation_stream_change_token(
                    conversation_id, recovery_snapshot=previous_source.snapshot if previous_source is not None else None
                )
                if change_token is None:
                    raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")
                title_wait_expired = (
                    last_emitted_snapshot is not None
                    and not last_emitted_snapshot["is_active"]
                    and 0 < _conversation_stream_pending_title_until(last_emitted_snapshot) <= time.time()
                )
                if (
                    change_token == last_change_token
                    and not change_token.get("recovery_changed", False)
                    and not title_wait_expired
                ):
                    await _wait_for_conversation_stream_change(wake_cursor, poll_interval=poll_interval)
                    continue
                if not await verify_conversation_access(conversation_id, user_id):
                    # A revoked viewer's open connection must close before reading the next update.
                    return
                if previous_source is not None and (
                    last_change_token is not None or change_token.get("recovery_changed", False)
                ):
                    # An established source refresh computes the exact cursor for
                    # indexed and parent-only changes alike. A preliminary parts
                    # statistics query would scan the same history redundantly.
                    # Reap/reconcile lifecycle state before capturing its source snapshot.
                    run_result = await _list_conversation_stream_runs(conversation_id)
                    snapshot = await _build_conversation_stream_snapshot(
                        conversation_id,
                        user_id,
                        run_result=run_result,
                        recovery_source=previous_source,
                        previous_snapshot=last_emitted_snapshot,
                    )
                    change_state_signature = _conversation_stream_change_signature(
                        _conversation_stream_change_state_from_snapshot(snapshot)
                    )
                else:
                    change_state = await _build_conversation_stream_change_state(conversation_id, user_id)
                    change_state_signature = _conversation_stream_change_signature(change_state)
                    if change_state_signature == last_change_state_signature and not title_wait_expired:
                        last_change_token = change_token
                        await _wait_for_conversation_stream_change(wake_cursor, poll_interval=poll_interval)
                        continue
                    snapshot = await _build_conversation_stream_snapshot(
                        conversation_id,
                        user_id,
                        conversation=change_state["_conversation"],
                        budget_warnings=change_state["cursor"]["budget_warning_signatures"],
                        run_result=change_state.get("_run_result"),
                        markers=change_state.get("_markers"),
                        pending_collaboration=change_state["cursor"]["pending_collaboration"],
                        recovery_source=previous_source,
                        previous_snapshot=last_emitted_snapshot,
                    )
                last_change_token = {**change_token, "recovery_changed": False}
            else:
                change_state = _conversation_stream_change_state_from_snapshot(snapshot)
                change_state_signature = _conversation_stream_change_signature(change_state)

            if last_emitted_snapshot is not None and snapshot.get("_delta_base_id") == id(last_emitted_snapshot):
                delta = snapshot["_delta"]

                def metadata(value: dict[str, Any]) -> dict[str, Any]:
                    return {key: item for key, item in value.items() if not key.startswith("_") and key != "messages"}

                changed = any(
                    delta[key] for key in ("messages", "changed_parts", "removed_message_ids", "removed_part_ids")
                ) or _conversation_snapshot_signature(metadata(snapshot)) != _conversation_snapshot_signature(
                    metadata(last_emitted_snapshot)
                )
                snapshot_signature = f"incremental:{id(snapshot)}" if changed else last_snapshot_signature
            else:
                if (
                    last_emitted_snapshot is not None
                    and last_snapshot_signature
                    and last_snapshot_signature.startswith("incremental:")
                ):
                    last_snapshot_signature = _conversation_snapshot_signature(last_emitted_snapshot)
                snapshot_signature = _conversation_snapshot_signature(snapshot)
            if snapshot_signature != last_snapshot_signature:
                event = _conversation_stream_snapshot_or_update_event(
                    "conversation_snapshot" if last_snapshot_signature is None else "conversation_update",
                    conversation_id,
                    snapshot,
                    previous_snapshot=last_emitted_snapshot,
                )
                if last_snapshot_signature is None:
                    recovery: dict[str, Any] = {}
                    if resume_cursor:
                        recovery.update(
                            {
                                "mode": CONVERSATION_STREAM_RECOVERY_MODE,
                                "requested_cursor": resume_cursor,
                                "last_seen_seq": resume_seq,
                            }
                        )
                    if attached_subscribers or failed_attach_root_call_ids:
                        recovery["detached_run_watchdog"] = {
                            "mode": "redis_shared_best_effort",
                            "attached_root_call_ids": [root_call_id for root_call_id, _token in attached_subscribers],
                            "failed_root_call_ids": failed_attach_root_call_ids,
                        }
                    if recovery:
                        event["recovery"] = recovery
                yield event
                last_snapshot_signature = snapshot_signature
                last_emitted_snapshot = snapshot
            if last_emitted_snapshot is not None:
                last_emitted_snapshot.update({key: value for key, value in snapshot.items() if key.startswith("_")})
            last_change_state_signature = change_state_signature

            if not snapshot["is_active"] and _conversation_stream_pending_title_until(snapshot) <= time.time():
                if watch_goal and _conversation_stream_has_open_goal(snapshot):
                    await _wait_for_conversation_stream_change(wake_cursor, poll_interval=poll_interval)
                    snapshot = None
                    continue

                max_seq = snapshot["cursor"]["max_seq"]
                # Suffix the complete-sentinel id so a reconnecting client's
                # `Last-Event-ID` can disambiguate it from the
                # snapshot/update event that fires immediately before it on
                # the same `max_seq`.
                yield conversation_stream_complete_event(
                    conversation_id=conversation_id,
                    event_id=_conversation_stream_sse_id(conversation_id, snapshot["cursor"]) + ":complete",
                    cursor=snapshot["cursor"],
                    seq=max_seq,
                )
                return

            await _wait_for_conversation_stream_change(wake_cursor, poll_interval=poll_interval)
            snapshot = None
    finally:
        for root_call_id, subscriber_token in attached_subscribers:
            try:
                await detached_run_subscriber_detached(root_call_id, subscriber_token)
            except Exception as exc:  # noqa: BLE001 - cleanup must continue for sibling root calls.
                logger.warning(f"Conversation stream subscriber detach failed for root call {root_call_id}: {exc}")


async def _conversation_stream_wire_events(
    events: AsyncGenerator[dict[str, Any], None],
) -> AsyncGenerator[dict[str, Any], None]:
    """Validate the public envelope once at HTTP handoff; keep domain JSON flexible."""
    async with aclosing(events) as owned:
        async for event in owned:
            yield ConversationStreamEvent.model_validate(event).model_dump(exclude_unset=True)


def _conversation_stream_pending_title_until(snapshot: dict[str, Any]) -> float:
    metadata = snapshot["conversation"]["metadata"]
    if TITLE_STATE_KEY not in metadata:
        return 0
    state = TitleState.model_validate(metadata[TITLE_STATE_KEY])
    return state.pending_until if state.pending_token is not None else 0


def _conversation_stream_has_open_goal(snapshot: dict[str, Any]) -> bool:
    conversation = snapshot.get("conversation")
    if not isinstance(conversation, dict):
        return False
    has_active_goal = conversation.get("has_active_goal")
    if not isinstance(has_active_goal, bool):
        return False
    return has_active_goal


# Router with authentication required for all routes
router = APIRouter(
    prefix="/conversations",
    tags=["conversations"],
    dependencies=[Depends(bind_selected_scope_partition)],
)


@router.post("", response_model=ConversationCreateResponse)
async def create_conversation(
    payload: ConversationCreateRequest,
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> ConversationCreateResponse:
    """Create a conversation row explicitly.

    Chat still lazily creates conversations, but SDKs and integrations need a
    concrete persisted conversation handle for multi-turn setup and title/state
    operations before the first message is sent.
    """
    try:
        if payload.origin_type not in CONVERSATION_ORIGIN_TYPES:
            raise HTTPException(
                status_code=400,
                detail=f"Unsupported origin_type: {payload.origin_type}",
            )
        agent_id = await _conversation_agent_id_or_default(payload.agent_id)
        access_grants = conversation_access_policy_to_grants(
            payload.conversation_access,
            tenant_grant_source=CONVERSATION_ACCESS_VISIBILITY_GRANT_SOURCE,
            share_grant_source=CONVERSATION_ACCESS_SHARE_GRANT_SOURCE,
        )
        if payload.origin_id is not None:
            conversation, created = await ConversationService.get_or_create_conversation_by_origin(
                owner_user_id=current_user.user_id,
                origin_type=payload.origin_type,
                origin_id=payload.origin_id,
                title=payload.title,
                agent_id=agent_id,
                metadata=payload.metadata,
                origin_metadata=payload.origin_metadata,
                access_grants=access_grants,
                context_refs=payload.context_refs,
            )
            if not created:
                required_access_level = (
                    "editor"
                    if payload.conversation_access is not None or payload.context_refs is not None
                    else "viewer"
                )
                await require_conversation_access(
                    conversation.id,
                    current_user.user_id,
                    required_access_level=required_access_level,
                )
                require_conversation_agent_scope(conversation, agent_id)
                if payload.conversation_access is not None:
                    await ConversationService.sync_managed_access_grants(
                        conversation_id=conversation.id,
                        access_grants=access_grants,
                        managed_sources=CONVERSATION_ACCESS_MANAGED_GRANT_SOURCES,
                    )
                if payload.context_refs is not None:
                    await ConversationService.sync_context_refs(
                        conversation_id=conversation.id,
                        context_refs=payload.context_refs,
                    )
        else:
            conversation = await ConversationService.create_conversation(
                owner_user_id=current_user.user_id,
                title=payload.title,
                agent_id=agent_id,
                metadata=payload.metadata,
                origin_type=payload.origin_type,
                origin_id=payload.origin_id,
                origin_metadata=payload.origin_metadata,
                access_grants=access_grants,
                context_refs=payload.context_refs,
            )
            created = True
        return ConversationCreateResponse(
            conversation=_conversation_metadata_payload(conversation),
            created=created,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e


@router.get("/{conversation_id}/grants", response_model=ConversationGrantListResponse)
async def list_conversation_grants(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> ConversationGrantListResponse:
    """List active access grants for a conversation."""
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="owner",
    )
    grants = await ConversationService.list_grants(conversation_id)
    return ConversationGrantListResponse(grants=[_conversation_grant_response(grant) for grant in grants])


@router.put("/{conversation_id}/grants", response_model=ConversationGrantResponse)
async def upsert_conversation_grant(
    payload: ConversationGrantRequest,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> ConversationGrantResponse:
    """Create or update a direct user share or tenant-wide read grant."""
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="owner",
    )
    try:
        grantee_type, grantee_id, access_level = validate_conversation_grant_values(
            payload.grantee_type,
            payload.grantee_id,
            payload.access_level,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    try:
        grant = await ConversationService.upsert_grant(
            conversation_id=conversation_id,
            grantee_type=grantee_type,
            grantee_id=grantee_id,
            access_level=access_level,
            grant_source=CONVERSATION_DIRECT_SHARE_GRANT_SOURCE,
            granted_by_user_id=current_user.user_id,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return _conversation_grant_response(grant)


@router.delete("/{conversation_id}/grants/{grant_id}", status_code=204)
async def revoke_conversation_grant(
    conversation_id: str = Path(..., description="The conversation ID"),
    grant_id: str = Path(..., description="The grant ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> None:
    """Revoke a direct conversation share."""
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="owner",
    )
    grants = await ConversationService.list_grants(conversation_id)
    grant = next((candidate for candidate in grants if candidate.id == grant_id), None)
    if grant is None:
        raise HTTPException(status_code=404, detail=f"Conversation grant {grant_id} not found")
    if grant.grant_source == CONVERSATION_OWNER_GRANT_SOURCE or grant.access_level == "owner":
        raise HTTPException(status_code=400, detail="Owner grants cannot be revoked through direct-share APIs")
    if not await ConversationService.revoke_grant(conversation_id, grant_id):
        raise HTTPException(status_code=404, detail=f"Conversation grant {grant_id} not found")


@router.get("", response_model=ConversationListResponse)
async def list_all_conversations(
    request: Request,
    current_user: AuthenticatedPrincipal = Security(
        get_current_principal,
        scopes=[MACHINE_CONVERSATIONS_SCOPE],
    ),
    limit: Annotated[int, Query(ge=1, le=100, description="Number of conversations to return")] = 50,
    cursor: Annotated[str | None, Query(description="Opaque live-page cursor")] = None,
    owner_user_id: str | None = None,
    owner_user_ids: Annotated[
        str | None,
        Query(description="Comma-separated canonical principal IDs to filter by conversation owner"),
    ] = None,
    agent_id: str | None = Query(None, description="Filter by agent ID"),
    created_from: Annotated[date | None, Query(description="Inclusive UTC creation date")] = None,
    created_before: Annotated[date | None, Query(description="Exclusive UTC creation date")] = None,
    topic_id: Annotated[
        str | None, Query(min_length=1, max_length=100, description="Filter by topic (tenant scope only)")
    ] = None,
    feedback: Literal["positive", "negative", "none"] | None = Query(
        None,
        description="Filter conversations by positive, negative, or absent feedback.",
    ),
    scope: Literal["visible", "tenant"] = Query(
        "visible",
        description="visible returns conversations granted to the caller; tenant requires admin or tenant-scope access",
    ),
    origin_type: str | None = Query(
        None,
        description="Filter by conversation origin_type; comma-separate multiple origin types",
    ),
    context_ref_system: str | None = Query(
        None,
        description="Filter by a conversation context ref system; requires context_ref_type and context_ref_id",
    ),
    context_ref_type: str | None = Query(
        None,
        description="Filter by a conversation context ref type; requires context_ref_system and context_ref_id",
    ),
    context_ref_id: str | None = Query(
        None,
        description="Filter by a conversation context ref id; requires context_ref_system and context_ref_type",
    ),
    context_ref_relationship: str | None = Query(
        None,
        description="Optional context-ref relationship filter",
    ),
    exclude_origin_type: str | None = Query(
        None,
        description="Exclude conversations with this origin_type; comma-separate multiple origin types",
    ),
    attention_status: AttentionStatusQuery | None = Query(
        None,
        description="Filter by derived attention status: needs_approval, needs_reply, needs_review, or none",
    ),
    access_level: ConversationAccessLevelQuery | None = Query(
        None,
        description="Filter by the caller's highest active conversation grant",
    ),
    unread: bool | None = Query(
        None,
        description="Filter by the caller's read state relative to the last user-visible message",
    ),
) -> ConversationListResponse:
    """
    List all conversations with pagination (tenant-scoped).

    Returns conversation summaries for sidebar display filtered by authenticated user's tenant.
    ``scope=tenant`` is intended for admin/service workflows and bypasses
    normal user grants after the caller passes the tenant-scope guard.

    Requires authentication.
    """
    if scope == "tenant":
        await _require_tenant_scope_conversation_access(current_user)
    else:
        _require_conversation_api_access(current_user)
    visibility = await resolve_conversation_read_visibility(request, current_user) if scope == "tenant" else None
    if "offset" in request.query_params:
        raise HTTPException(400, detail="offset is not supported; use cursor pagination")
    if topic_id is not None and scope != "tenant":
        raise HTTPException(status_code=400, detail="Topic filters require tenant scope")
    try:
        owner_user_id = _validate_owner_user_id_filter(owner_user_id)
        validated_owner_user_ids = _validate_owner_user_ids_filter(owner_user_ids)
        if owner_user_id is not None and validated_owner_user_ids is not None:
            raise HTTPException(status_code=400, detail="Use either owner_user_id or owner_user_ids, not both")
        validate_conversation_origin_type_filter(origin_type)
        validate_conversation_origin_type_filter(exclude_origin_type, field_name="exclude_origin_type")
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    try:
        context_ref_filter = _conversation_context_ref_filter(
            ref_system=context_ref_system,
            ref_type=context_ref_type,
            ref_id=context_ref_id,
            relationship=context_ref_relationship,
        )
        if created_from is not None and created_before is not None and created_from >= created_before:
            raise HTTPException(422, detail="created_before must be after created_from")
    except HTTPException:
        await _reject_unknown_agent_filter_first(agent_id)
        raise
    effective_exclude_origin_type = (
        exclude_origin_type if origin_type is not None or exclude_origin_type is not None else EXPERIMENT_ORIGIN_TYPE
    )
    user_filter = None if scope == "tenant" else current_user.user_id
    filters = ConversationPageFilters(
        user_id=user_filter,
        owner_user_id=owner_user_id,
        owner_user_ids=None if validated_owner_user_ids is None else tuple(validated_owner_user_ids),
        agent_id=agent_id,
        feedback=feedback,
        origin_type=origin_type,
        context_ref_filter=context_ref_filter,
        exclude_origin_type=effective_exclude_origin_type,
        attention_status=attention_status,
        attention_user_id=current_user.user_id,
        access_level=access_level,
        unread=unread,
        viewer_user_id=current_user.user_id,
        created_from=created_from,
        created_before=created_before,
        topic_id=topic_id,
    )
    context = conversation_cursor_context(request, current_user, scope=scope, filters=filters, visibility=visibility)
    after = None if cursor is None else decode_conversation_cursor(cursor, context=context)
    db = await get_database()
    read_session = (
        agent_metadata_read_session(db, agent_id=agent_id) if agent_id is not None else db.async_session_factory()
    )
    async with read_session as session:
        if agent_id is not None:
            await get_active_agent_catalog_entry(agent_id, session=session)
        else:
            await session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        try:
            page = await ConversationService.list_conversation_page(
                filters=filters, limit=limit, after=after, visibility=visibility, session=session
            )
        except PermissionError as exc:
            raise HTTPException(403, detail="Conversation scope does not match the authenticated tenant.") from exc

        owner_profiles = {}
        if scope == "tenant":
            partition = current_runtime_scope_partition()
            partitions = (
                visibility.scope_partition_keys
                if visibility is not None
                else (None if partition is None else (partition,))
            )
            owner_profiles = await load_principal_displays(
                session,
                tenant_name=current_user.tenant_name,
                principal_ids=[conv.owner_user_id for conv in page.conversations if conv.owner_user_id is not None],
                partition_keys=partitions,
            )

    next_cursor = None
    if page.has_more:
        last = page.conversations[-1]
        next_cursor = encode_conversation_cursor(ConversationPagePosition(last.updated_at, last.id), context=context)
    return ConversationListResponse(
        conversations=[
            ConversationCursorSummary(
                **_conversation_summary_payload(conv),
                owner_principal=owner_profiles.get(conv.owner_user_id),
            )
            for conv in page.conversations
        ],
        next_cursor=next_cursor,
        has_more=page.has_more,
    )


@router.get("/counts", response_model=ConversationCountsResponse)
async def count_conversation_inbox(
    current_user: AuthenticatedPrincipal = Security(
        get_current_principal,
        scopes=[MACHINE_CONVERSATIONS_SCOPE],
    ),
    agent_id: str | None = Query(None, description="Filter by agent ID"),
    scope: Literal["visible", "tenant"] = Query(
        "visible",
        description="visible counts conversations granted to the caller; tenant requires admin or tenant-scope access",
    ),
    origin_type: str | None = Query(
        None,
        description="Filter by conversation origin_type; comma-separate multiple origin types",
    ),
    context_ref_system: str | None = Query(
        None,
        description="Filter by a conversation context ref system; requires context_ref_type and context_ref_id",
    ),
    context_ref_type: str | None = Query(
        None,
        description="Filter by a conversation context ref type; requires context_ref_system and context_ref_id",
    ),
    context_ref_id: str | None = Query(
        None,
        description="Filter by a conversation context ref id; requires context_ref_system and context_ref_type",
    ),
    context_ref_relationship: str | None = Query(
        None,
        description="Optional context-ref relationship filter",
    ),
    exclude_origin_type: str | None = Query(
        None,
        description="Exclude conversations with this origin_type; comma-separate multiple origin types",
    ),
    access_level: ConversationAccessLevelQuery | None = Query(
        None,
        description="Filter by the caller's highest active conversation grant",
    ),
    unread: bool | None = Query(
        None,
        description="Unsupported for aggregate counts; use the read and unread buckets in the response",
    ),
) -> ConversationCountsResponse:
    """Return aggregate inbox counts with one API request."""
    if unread is not None:
        raise HTTPException(status_code=400, detail="unread filter is not supported for aggregate conversation counts")
    # Tenant-scope M2M callers may carry only the all-conversations scope, so branch before user-scope auth.
    if scope == "tenant":
        await _require_tenant_scope_conversation_access(current_user)
    else:
        _require_conversation_api_access(current_user)
    try:
        validate_conversation_origin_type_filter(origin_type)
        validate_conversation_origin_type_filter(exclude_origin_type, field_name="exclude_origin_type")
        try:
            context_ref_filter = _conversation_context_ref_filter(
                ref_system=context_ref_system,
                ref_type=context_ref_type,
                ref_id=context_ref_id,
                relationship=context_ref_relationship,
            )
        except HTTPException:
            await _reject_unknown_agent_filter_first(agent_id)
            raise
        user_filter = None if scope == "tenant" else current_user.user_id
        db = await get_database()
        read_session = (
            agent_metadata_read_session(db, agent_id=agent_id) if agent_id is not None else db.async_session_factory()
        )
        async with read_session as session:
            if agent_id is not None:
                await get_active_agent_catalog_entry(agent_id, session=session)
            counts = await ConversationService.count_conversation_inbox(
                user_id=user_filter,
                agent_id=agent_id,
                origin_type=origin_type,
                context_ref_filter=context_ref_filter,
                exclude_origin_type=(
                    exclude_origin_type
                    if origin_type is not None or exclude_origin_type is not None
                    else EXPERIMENT_ORIGIN_TYPE
                ),
                attention_user_id=current_user.user_id,
                access_level=access_level,
                unread=unread,
                viewer_user_id=current_user.user_id,
                session=session,
            )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return ConversationCountsResponse(**counts)


@router.get("/search", response_model=ConversationSearchResponse)
async def search_conversations(
    q: str = Query(..., min_length=1, description="Search text for titles and visible user/assistant messages"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
    limit: int = Query(20, ge=1, le=100, description="Maximum number of conversations to return"),
    exclude_origin_type: str | None = Query(
        None,
        description="Exclude conversations with this origin_type; comma-separate multiple origin types",
    ),
) -> ConversationSearchResponse:
    """Search the current user's conversation titles and flat chat history."""
    search_text = q.strip()
    if not search_text:
        raise HTTPException(status_code=400, detail="Search query cannot be blank")
    conversations = await ConversationService.search_conversations(
        search_text,
        limit=limit,
        user_id=current_user.user_id,
        exclude_origin_type=exclude_origin_type or EXPERIMENT_ORIGIN_TYPE,
        attention_user_id=current_user.user_id,
    )
    return ConversationSearchResponse(
        conversations=[ConversationSummary(**_conversation_summary_payload(conv)) for conv in conversations],
        total=len(conversations),
        limit=limit,
        query=search_text,
    )


@router.get("/titles", response_model=ConversationTitlesResponse)
async def list_conversation_titles(
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> ConversationTitlesResponse:
    """Return the titles of the caller's 1000 most recently updated conversations, keyed by conversation id."""
    conversations = await ConversationService.list_conversations(
        user_id=current_user.user_id,
        limit=1000,
        offset=0,
        exclude_origin_type=EXPERIMENT_ORIGIN_TYPE,
    )
    return ConversationTitlesResponse(titles={conv.id: conv.title or "New Conversation" for conv in conversations})


@router.get("/{conversation_id}", response_model=ConversationMetadataResponse)
async def get_conversation(
    request: Request,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
    scope: Literal["visible", "tenant"] = Query(
        "visible",
        description="visible returns conversations granted to the caller; tenant requires admin or tenant-scope access",
    ),
):
    """Get conversation metadata only (no messages or timeline).

    Cheap lookup for polling whether a conversation has been updated. For the
    full message history use ``/timeline``.
    """
    if scope == "tenant":
        await _require_tenant_scope_conversation_access(current_user)
    else:
        await require_conversation_access(
            conversation_id,
            current_user.user_id,
        )

    visibility = await resolve_conversation_read_visibility(request, current_user) if scope == "tenant" else None
    conversation = await ConversationService.get_conversation(
        conversation_id,
        user_id=None if scope == "tenant" else current_user.user_id,
        **({"visibility": visibility} if visibility is not None else {}),
    )
    if not conversation:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")

    payload = _conversation_metadata_payload(conversation)
    payload["attention_status"] = await ConversationService.get_attention_status(
        conversation_id,
        current_user.user_id,
    )
    return payload


@router.get("/{conversation_id}/info", response_model=ConversationInfoResponse)
async def get_conversation_info_view(
    request: Request,
    conversation_id: Annotated[str, Path(description="The conversation ID")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_conversation_principal)],
    scope: Literal["visible", "tenant"] = Query("visible"),
) -> ConversationInfoResponse:
    """Return compact admin-only conversation diagnostics."""
    await require_tenant_admin_principal(
        current_user,
        detail="Tenant admin permission required for conversation info.",
    )
    if scope == "visible":
        await require_conversation_access(conversation_id, current_user.user_id)
    visibility = await resolve_conversation_read_visibility(request, current_user) if scope == "tenant" else None
    if scope == "tenant" and (visibility is not None or current_runtime_scope_partition() is not None):
        conversation = await ConversationService.get_conversation(
            conversation_id, **({"visibility": visibility} if visibility is not None else {})
        )
        if conversation is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
    info = await get_conversation_info(conversation_id)
    if info is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return ConversationInfoResponse(
        conversation_id=info.conversation_id,
        owner_user_id=info.owner_user_id,
        total_cost_usd=canonical_decimal(info.total_cost_usd),
        message_count=info.message_count,
        tool_call_count=info.tool_call_count,
        artifact_count=info.artifact_count,
        duration_seconds=info.duration_seconds,
    )


@router.get("/{conversation_id}/artifacts", response_model=list[ArtifactResponse])
async def list_conversation_artifacts(
    conversation_id: Annotated[str, Path(description="The conversation ID")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_conversation_principal)],
    scope: Annotated[Literal["visible", "tenant"], Query()] = "visible",
) -> list[ArtifactResponse]:
    """List the conversation's published artifacts in creation order."""
    if scope == "tenant":
        await require_tenant_admin_principal(current_user, detail="Tenant admin permission required")
        if await ConversationService.get_conversation(conversation_id) is None:
            raise HTTPException(status_code=404, detail="Conversation not found")
    else:
        await require_conversation_access(conversation_id, current_user.user_id)
    artifacts = await ArtifactService.get_artifacts_by_conversation(conversation_id)
    return await artifacts_to_responses(
        [artifact for artifact in artifacts if not ArtifactService.is_internal_artifact_type(artifact.artifact_type)]
    )


async def _run_conversation_goal_action(
    *,
    conversation_id: str,
    current_user: AuthenticatedPrincipal,
    payload: GoalActionRequest | None,
    action: Callable[..., Awaitable[GoalSnapshot]],
) -> GoalOverviewResponse:
    _require_goal_feature_tenant(current_user)
    conversation = await _require_conversation_mutation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="editor",
    )

    if not conversation:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")

    try:
        snapshot = await action(
            conversation_id,
            user_id=current_user.user_id,
            status_message=payload.status_message if payload is not None else None,
        )
    except GoalNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except GoalServiceError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return await _goal_overview_for_snapshot(
        conversation_id=conversation_id,
        snapshot=snapshot,
        user_id=current_user.user_id,
    )


def _require_goal_feature_tenant(current_user: AuthenticatedPrincipal) -> None:
    try:
        require_goal_feature_enabled(current_user.tenant_name)
    except GoalFeatureDisabledError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc


class CompareVariantSelectRequest(BaseModel):
    """Keep one compare variant and discard its siblings."""

    model_config = ConfigDict(extra="forbid")

    root_call_id: str = Field(..., min_length=1, max_length=CALL_ID_MAX_LENGTH)


class CompareVariantSelectResponse(BaseModel):
    """Outcome of selecting a compare variant."""

    model_config = ConfigDict(extra="forbid")

    conversation_id: str
    kept_root_call_id: str
    discarded_root_call_ids: list[str]
    parts_replaced: int


async def _cancel_compare_variant_runs(
    root_call_ids: Sequence[str],
    *,
    tenant: str | None,
    user_id: str | None,
) -> list[str]:
    """Deliver recorded private response handles; return those still live.

    Compare variants are sibling root executions of a single turn and only
    variant 0 owns the turn's ``conversation_runs`` row, so the conversation-wide
    helper cannot express "stop these two, keep that one" — each loser is
    cancelled by its saved private handle under the producer's actor. The public
    turn root is never substituted for an unproven historical handle. A handle
    the registry no longer knows has
    already finished and needs no settle wait.
    """
    cancelled: list[str] = []
    for root_call_id in root_call_ids:
        if await cancel_call(root_call_id, tenant=tenant, user_id=user_id):
            cancelled.append(root_call_id)
    return cancelled


async def _wait_for_compare_variant_runs_to_stop(root_call_ids: Sequence[str]) -> list[str]:
    """Return the handles still active after one bounded settle window.

    Waited concurrently because the losers wind down in parallel: one wait per
    variant in sequence would multiply the window by the size of the group.
    """
    if not root_call_ids:
        return []
    settled = await asyncio.gather(
        *(
            wait_for_call_inactive(
                root_call_id,
                timeout=COMPARE_VARIANT_SETTLE_WAIT_SECONDS,
                poll_interval=COMPARE_VARIANT_SETTLE_POLL_INTERVAL_SECONDS,
            )
            for root_call_id in root_call_ids
        )
    )
    return [root_call_id for root_call_id, is_settled in zip(root_call_ids, settled, strict=True) if not is_settled]


@router.post("/{conversation_id}/compare/select", response_model=CompareVariantSelectResponse)
async def select_compare_variant(
    payload: CompareVariantSelectRequest = Body(...),
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> CompareVariantSelectResponse:
    """Keep one compare variant and supersede the rest.

    Selection has to be durable. Both chat clients used to drop the losing
    variants from local state only, so every discarded variant stayed in
    ``conversation_parts`` and came back on reload.

    Discarded variants are soft-replaced (``replaced_at``), matching regenerate:
    active-view readers stop showing them, while cost and usage rows survive —
    the variants really were generated and really were billed.

    Selection atomically revokes the recorded losing response scopes and replaces
    their active parts before cancellation delivery. A delayed loser cannot
    append new active rows after selection, even if delivery is unavailable.
    """
    # Selecting discards the sibling variants, so this is a write.
    conversation = await _require_conversation_mutation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="editor",
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")

    try:
        sibling_root_call_ids, parts_replaced, writer = await ConversationService.select_compare_variant(
            conversation_id, payload.root_call_id, selector_user_id=current_user.user_id
        )
    except RootTurnAuthorityLost as exc:
        raise HTTPException(status_code=409, detail="Selected compare response is no longer available.") from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=404,
            detail=f"No compare variant {payload.root_call_id!r} in conversation {conversation_id}.",
        ) from exc

    discarded = [root for root in sibling_root_call_ids if root != payload.root_call_id]
    # Historical groups have no registered private handles. Do not guess an
    # active cancellation token from a public root or the selecting editor.
    cancelled = await _cancel_compare_variant_runs(
        [handle for _root, handle in writer.cancellation_handles] if writer is not None else [],
        tenant=current_user.tenant_name,
        user_id=writer.actor_id if writer is not None else None,
    )
    unsettled = await _wait_for_compare_variant_runs_to_stop(cancelled)
    if unsettled:
        logger.warning(
            "Revoked compare responses are still draining",
            event="compare_variant_cancellation_not_settled",
            data={"conversation_id": conversation_id, "cancellation_handles": unsettled},
        )
    logger.info(
        "Compare variant selected",
        data={
            "conversation_id": conversation_id,
            "kept_root_call_id": payload.root_call_id,
            "discarded_root_call_ids": discarded,
            "cancelled_response_handles": cancelled,
            "selected_by_user_id": current_user.user_id,
            "parts_replaced": parts_replaced,
        },
    )
    return CompareVariantSelectResponse(
        conversation_id=conversation_id,
        kept_root_call_id=payload.root_call_id,
        discarded_root_call_ids=discarded,
        parts_replaced=parts_replaced,
    )


@router.post("/{conversation_id}/goal", response_model=GoalOverviewResponse, status_code=201)
async def start_conversation_goal(
    http_request: Request,
    payload: GoalStartRequest,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
    eval_environment: Annotated[str | None, Header(alias="X-AgentFlow-Eval-Environment")] = None,
) -> GoalOverviewResponse:
    """Start and activate a goal for the conversation side panel."""
    if eval_environment is not None:
        # Older runners use this route with the machine-only eval header.
        from app.endpoints.internal_evals import require_goal_seed_environment

        require_goal_seed_environment(current_user, eval_environment)
    return await start_authorized_conversation_goal(
        http_request, payload, conversation_id, current_user, eval_environment
    )


async def start_authorized_conversation_goal(
    http_request: Request,
    payload: GoalStartRequest,
    conversation_id: str,
    current_user: AuthenticatedPrincipal,
    eval_environment: str | None,
) -> GoalOverviewResponse:
    current_user = await get_execution_principal(http_request, current_user)
    _require_goal_feature_tenant(current_user)
    conversation = await _require_conversation_mutation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="editor",
    )

    if not conversation:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")
    if not conversation.agent_id:
        raise HTTPException(status_code=400, detail="Conversation goal start requires an agent.")
    await bind_knowledge_base_scope_authority(http_request, current_user)

    try:
        budget_context = current_user.runtime_budget_context
        if budget_context is None:
            raise HTTPException(status_code=503, detail="Goal budget context is unavailable.")
        metadata = {GOAL_BUDGET_CONTEXT_METADATA_KEY: goal_budget_context_payload(budget_context)}
        knowledge_base_scope = get_knowledge_base_scope()
        if knowledge_base_scope is not None:
            metadata[GOAL_KNOWLEDGE_BASE_SCOPE_METADATA_KEY] = goal_knowledge_base_scope_payload(knowledge_base_scope)
        snapshot = await GoalService.create_goal(
            payload.to_goal_create(
                conversation_id=conversation_id,
                created_by_user_id=current_user.user_id,
                metadata=metadata,
            )
        )
    except ActiveGoalConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except GoalDeadlineNotFutureError as exc:
        raise RequestValidationError(
            [{"type": "value_error", "loc": ("body", "deadline_at"), "msg": f"Value error, {exc}"}]
        ) from exc
    except GoalServiceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if eval_environment is None:
        fire_and_forget(
            _generate_title_background(conversation_id, _goal_title_seed(snapshot), budget_context=budget_context),
            description="generate conversation title",
            on_error=_log_title_generation_error(conversation_id),
        )

    try:
        from framework.execution.scoped_runtime import capture_runtime_model_policy_overlay

        model_policy_overlay = capture_runtime_model_policy_overlay(current_user)
        if eval_environment is None:
            await create_and_enqueue_goal_start_follow_up(
                snapshot=snapshot,
                user_id=current_user.user_id,
                agent_id=conversation.agent_id,
                model_policy_overlay=model_policy_overlay,
                budget_context=budget_context,
            )
        else:
            run = await create_goal_start_follow_up_run(
                snapshot=snapshot,
                user_id=current_user.user_id,
                agent_id=conversation.agent_id,
            )
            if run.root_call_id is None:
                raise RuntimeError("Goal start driver run is missing its root call id.")
            with eval_environment_scope(eval_environment):
                from framework.execution.model_policy_snapshot import runtime_model_policy_overlay_scope

                with runtime_model_policy_overlay_scope(model_policy_overlay, principal=current_user):
                    result = await run_goal_start_follow_up(
                        snapshot,
                        conversation_run_id=run.id,
                        root_call_id=run.root_call_id,
                    )
            if result is None:
                raise RuntimeError("Goal start driver did not return durable goal state.")
            snapshot = result
    except Exception as exc:  # noqa: BLE001 - goal already exists; surface the failed automation in goal state.
        logger.error(
            "Goal start follow-up failed",
            event="goal_start_follow_up_enqueue_failed",
            data={"conversation_id": conversation_id, "goal_id": snapshot.goal.id, "error_type": type(exc).__name__},
            exc_info=True,
        )
        failure_snapshot = await record_goal_start_follow_up_failure(
            snapshot,
            {"error_type": type(exc).__name__, "error_message": str(exc)},
        )
        if failure_snapshot is not None:
            snapshot = failure_snapshot
        if eval_environment is not None:
            raise

    return await _goal_overview_for_snapshot(
        conversation_id=conversation_id,
        snapshot=snapshot,
        user_id=current_user.user_id,
    )


@router.get("/{conversation_id}/goal", response_model=GoalOverviewResponse)
async def get_conversation_goal_overview(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> GoalOverviewResponse:
    """Get the latest goal overview for the conversation side panel."""
    _require_goal_feature_tenant(current_user)
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
    )

    conversation = await ConversationService.get_conversation(conversation_id)
    if not conversation:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")

    snapshot = await GoalService.get_latest_conversation_goal(conversation_id)
    return await _goal_overview_for_snapshot(
        conversation_id=conversation_id,
        user_id=current_user.user_id,
        snapshot=snapshot,
    )


@router.get("/{conversation_id}/goal/events", response_model=GoalEventsResponse)
async def get_conversation_goal_events(
    conversation_id: str = Path(..., description="The conversation ID"),
    before_sequence: int | None = Query(
        None,
        ge=1,
        le=9_223_372_036_854_775_807,
        description="Return events before this sequence",
    ),
    limit: int = Query(50, ge=1, le=100, description="Number of goal events to return"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> GoalEventsResponse:
    """Page through events for the latest visible conversation goal."""
    _require_goal_feature_tenant(current_user)
    await require_conversation_access(conversation_id, current_user.user_id)

    snapshot = await GoalService.get_latest_conversation_goal(conversation_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} has no goal")

    events = await GoalService.list_recent_events(
        snapshot.goal.id,
        before_sequence=before_sequence,
        limit=limit + 1,
    )
    has_more = len(events) > limit
    page_events = events[-limit:]
    next_status_event = (
        await GoalService.get_next_status_event(
            snapshot.goal.id,
            after_sequence=page_events[-1].sequence,
        )
        if before_sequence is not None and page_events
        else None
    )
    return GoalEventsResponse(
        goal_id=snapshot.goal.id,
        events=list(
            reversed(
                goal_event_responses(
                    snapshot,
                    page_events,
                    next_status_event=next_status_event,
                )
            )
        ),
        has_more=has_more,
    )


@router.patch("/{conversation_id}/goal", response_model=GoalOverviewResponse)
async def update_conversation_goal(
    payload: GoalUpdateRequest,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> GoalOverviewResponse:
    """Update objective, deadline, or operating boundaries for the latest visible goal."""
    _require_goal_feature_tenant(current_user)
    conversation = await _require_conversation_mutation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="editor",
    )
    if conversation is None:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")

    snapshot = await GoalService.get_latest_conversation_goal(conversation_id)
    if snapshot is None:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} has no goal")
    try:
        snapshot = await GoalService.update_goal_details(
            snapshot.goal.id,
            payload.to_goal_details_update(actor_id=current_user.user_id),
        )
    except GoalNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except GoalVersionConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except GoalDeadlineNotFutureError as exc:
        raise RequestValidationError(
            [{"type": "value_error", "loc": ("body", "deadline_at"), "msg": f"Value error, {exc}"}]
        ) from exc
    except GoalServiceError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    return await _goal_overview_for_snapshot(
        conversation_id=conversation_id,
        user_id=current_user.user_id,
        snapshot=snapshot,
    )


@router.post("/{conversation_id}/goal/pause", response_model=GoalOverviewResponse)
async def pause_conversation_goal(
    payload: GoalActionRequest | None = Body(default=None),
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> GoalOverviewResponse:
    """Pause the current visible goal so it stops steering future agent turns."""
    return await _run_conversation_goal_action(
        conversation_id=conversation_id,
        current_user=current_user,
        payload=payload,
        action=GoalService.pause_conversation_goal,
    )


@router.post("/{conversation_id}/goal/cancel", response_model=GoalOverviewResponse)
async def cancel_conversation_goal(
    payload: GoalActionRequest | None = Body(default=None),
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> GoalOverviewResponse:
    """Cancel the current open goal."""
    overview = await _run_conversation_goal_action(
        conversation_id=conversation_id,
        current_user=current_user,
        payload=payload,
        action=GoalService.cancel_conversation_goal,
    )
    await cancel_active_runs_for_conversation(
        conversation_id,
        tenant=current_user.tenant_name,
        user_id=current_user.user_id,
        origin_type="goal_progress",
    )
    return overview


@router.post("/{conversation_id}/goal/check-now", response_model=GoalOverviewResponse, status_code=202)
async def check_conversation_goal_now(
    http_request: Request,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> GoalOverviewResponse:
    """Request an immediate reassessment of the current open goal."""
    current_user = await get_execution_principal(http_request, current_user)
    _require_goal_feature_tenant(current_user)
    conversation = await _require_conversation_mutation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="editor",
    )

    if not conversation:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")

    snapshot = await GoalService.get_latest_conversation_goal(conversation_id)
    if snapshot is None or not snapshot.is_open:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} has no open goal")
    if snapshot.goal.status == "paused":
        raise HTTPException(status_code=409, detail="Resume the goal first.")
    if snapshot.goal.status == "blocked":
        raise HTTPException(status_code=409, detail="Reply in chat to unblock this goal.")
    budget_context = current_user.runtime_budget_context
    if budget_context is None:
        raise HTTPException(status_code=503, detail="Goal budget context is unavailable.")

    try:
        from framework.execution.scoped_runtime import capture_runtime_model_policy_overlay

        await enqueue_goal_check_now(
            snapshot=snapshot,
            user_id=current_user.user_id,
            model_policy_overlay=capture_runtime_model_policy_overlay(current_user),
            budget_context=budget_context,
        )
    except GoalBackgroundRunInFlightError as exc:
        raise HTTPException(status_code=409, detail="The agent is already working on this goal.") from exc
    except GoalCheckNowAlreadyQueuedError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    return await _goal_overview_for_snapshot(
        conversation_id=conversation_id,
        snapshot=snapshot,
        user_id=current_user.user_id,
    )


@router.post("/{conversation_id}/goal/resume", response_model=GoalOverviewResponse)
async def resume_conversation_goal(
    http_request: Request,
    payload: GoalActionRequest | None = Body(default=None),
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> GoalOverviewResponse:
    """Resume a paused goal and make it active goal context again."""
    current_user = await get_execution_principal(http_request, current_user)
    from framework.execution.model_policy_snapshot import runtime_model_policy_overlay_scope
    from framework.execution.scoped_runtime import capture_runtime_model_policy_overlay

    with runtime_model_policy_overlay_scope(
        capture_runtime_model_policy_overlay(current_user),
        principal=current_user,
    ):
        return await _run_conversation_goal_action(
            conversation_id=conversation_id,
            current_user=current_user,
            payload=payload,
            action=GoalService.resume_conversation_goal,
        )


@router.post("/{conversation_id}/goal/reopen", response_model=GoalOverviewResponse)
async def reopen_conversation_goal(
    http_request: Request,
    payload: GoalActionRequest | None = Body(default=None),
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> GoalOverviewResponse:
    """Reopen the latest terminal goal and make it active goal context again."""
    current_user = await get_execution_principal(http_request, current_user)

    async def _reopen_action(
        action_conversation_id: str,
        *,
        user_id: str,
        status_message: str | None = None,
    ) -> GoalSnapshot:
        return await GoalService.reopen_conversation_goal(
            action_conversation_id,
            triggered_by_id=user_id,
            run_user_id=user_id,
            status_message=status_message or "Reopened by user.",
        )

    from framework.execution.model_policy_snapshot import runtime_model_policy_overlay_scope
    from framework.execution.scoped_runtime import capture_runtime_model_policy_overlay

    with runtime_model_policy_overlay_scope(
        capture_runtime_model_policy_overlay(current_user),
        principal=current_user,
    ):
        return await _run_conversation_goal_action(
            conversation_id=conversation_id,
            current_user=current_user,
            payload=payload,
            action=_reopen_action,
        )


@router.post("/{conversation_id}/goal/archive", response_model=GoalOverviewResponse)
async def archive_conversation_goal(
    payload: GoalActionRequest | None = Body(default=None),
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> GoalOverviewResponse:
    """Archive the latest visible goal and clear active goal mode for the conversation."""
    return await _run_conversation_goal_action(
        conversation_id=conversation_id,
        current_user=current_user,
        payload=payload,
        action=GoalService.archive_conversation_goal,
    )


@router.get("/{conversation_id}/cached-results/{cache_id}", response_model=ConversationCachedResultResponse)
async def get_cached_result(
    conversation_id: str = Path(..., description="The conversation ID"),
    cache_id: str = Path(..., description="The cached result ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
):
    """Retrieve the full cached payload behind a cached tool-result reference."""
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
    )
    from framework.exceptions import ToolError
    from framework.tools.builtins.cached_result import read_visible_cached_tool_result

    try:
        result = await read_visible_cached_tool_result(conversation_id, cache_id)
    except ToolError as error:
        raise HTTPException(status_code=404, detail=error.message) from error
    if result is None:
        raise HTTPException(status_code=404, detail="Cached result not found")
    return {"id": cache_id, "conversation_id": conversation_id, "data": result.value}


@router.get("/{conversation_id}/cached-results/{cache_id}/items", response_model=ConversationCachedResultItemsResponse)
async def get_cached_result_items(
    conversation_id: str = Path(..., description="The conversation ID"),
    cache_id: str = Path(..., description="The cached result ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
):
    """Retrieve just the item list from a cached tool-result reference."""
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
    )
    from framework.exceptions import ToolError
    from framework.tools.builtins.cached_result import read_visible_cached_tool_result

    try:
        result = await read_visible_cached_tool_result(conversation_id, cache_id)
    except ToolError as error:
        raise HTTPException(status_code=404, detail=error.message) from error
    items = cached_result_items(result.tool_name, result.value) if result is not None else None
    if items is None:
        raise HTTPException(status_code=404, detail="Cached result items not found")
    return {"cache_id": cache_id, "conversation_id": conversation_id, "items": items}


@router.get("/{conversation_id}/datasets/{cache_id}", response_model=ConversationDatasetResponse)
async def get_conversation_dataset(
    conversation_id: str = Path(..., description="The conversation ID"),
    cache_id: str = Path(..., description="The cached result ID a view binds"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
):
    """Return the full dataset behind a ref-bound view, durable beyond the result-cache TTL."""
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
    )
    if _DATASET_CACHE_ID.fullmatch(cache_id) is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    try:
        resolved = await resolve_dataset(conversation_id, cache_id)
    except DatasetUnavailableError as exc:
        raise HTTPException(status_code=422, detail=redact_text(str(exc))) from exc
    if resolved is None:
        raise HTTPException(status_code=404, detail="Dataset not found")
    return ConversationDatasetResponse(
        cache_id=resolved.cache_id,
        tool_name=resolved.tool_name,
        tool_call_id=resolved.tool_call_id,
        created_at=resolved.created_at.isoformat(),
        columns=resolved.dataset.columns,
        rows=resolved.dataset.rows,
        total_rows=len(resolved.dataset.rows),
        truncated=resolved.truncated,
        partial_periods=(
            ConversationDatasetPartialPeriods(
                column=resolved.partial_periods.column, values=resolved.partial_periods.values
            )
            if resolved.partial_periods is not None
            else None
        ),
        note=resolved.note,
    )


@router.get(
    "/{conversation_id}/messages",
    response_model=ConversationMessageListResponse,
)
async def list_conversation_messages(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
    limit: int = Query(50, ge=1, le=500, description="Number of messages to return"),
    offset: int = Query(0, ge=0, description="Number of messages to skip"),
) -> ConversationMessageListResponse:
    """List flat user/assistant messages for SDK conversation history."""
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
    )
    (message_parts, total), runs, artifact_privacy = await asyncio.gather(
        ConversationService.list_conversation_message_parts(
            conversation_id,
            limit=limit,
            offset=offset,
        ),
        ConversationService.list_runs(conversation_id, limit=CONVERSATION_GUARDRAIL_REVIEW_RUN_LIMIT),
        load_artifact_privacy_context(conversation_id),
    )
    message_parts = await expand_visible_citation_parts(
        withhold_drafts_from_parts(message_parts, artifact_privacy), surface="conversation_messages"
    )
    runs_by_message_id = index_runs_by_message_id(runs)
    messages = [
        message
        for part in message_parts
        if (message := _conversation_part_message_response(part, runs_by_message_id=runs_by_message_id)) is not None
    ]
    return ConversationMessageListResponse(
        messages=messages,
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/{conversation_id}/messages",
    response_model=ConversationMessageResponse,
)
async def add_conversation_message(
    payload: ConversationMessageCreateRequest,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> ConversationMessageResponse:
    """Append a manual user message to a conversation."""
    await _require_conversation_mutation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="editor",
    )
    tag_span("conversation_id", conversation_id)

    from app.endpoints.chat_preparation import _reserve_seq_and_persist_user_message

    message_id = payload.message_id or build_call_id("msg")
    await _reserve_seq_and_persist_user_message(
        conversation_id=conversation_id,
        content=payload.content,
        message_id=message_id,
        extra_metadata=payload.metadata,
        log_label="manual conversation",
    )
    part = await ConversationService.get_conversation_part(message_id)
    response = _conversation_part_message_response(part)
    if response is None:
        raise HTTPException(status_code=500, detail="Failed to create conversation message")
    return response


@router.get("/{conversation_id}/timeline", response_model=ConversationTimelineResponse)
async def get_conversation_timeline(
    request: Request,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
    scope: Literal["visible", "tenant"] = Query(
        "visible",
        description="visible returns conversations granted to the caller; tenant requires admin or tenant-scope access",
    ),
):
    """
    Get a canonical UI-ready conversation timeline.

    Returns:
    - user-visible messages ordered by seq
    - timeline events (tool/sub-agent containers) attached per assistant message, ordered by seq
    """
    if scope == "tenant":
        await _require_tenant_scope_conversation_access(current_user)

    visibility = await resolve_conversation_read_visibility(request, current_user) if scope == "tenant" else None
    db = await get_database()
    timeline, budget_warnings, artifact_privacy = await asyncio.gather(
        db.get_conversation_timeline_data(
            conversation_id,
            user_id=current_user.user_id,
            run_limit=None,
            require_user_grant=scope == "visible",
            scope_partition_key=None if visibility is not None else current_runtime_scope_partition(),
            **({"scope_partition_keys": visibility.scope_partition_keys} if visibility is not None else {}),
        ),
        list_budget_warnings_for_viewer(conversation_id, current_user.user_id),
        load_artifact_privacy_context(conversation_id),
    )
    if timeline is None:
        detail = "Conversation not found" if scope == "visible" else f"Conversation {conversation_id} not found"
        raise HTTPException(status_code=404, detail=detail)
    conversation = timeline.conversation
    parts = withhold_drafts_from_parts(timeline.parts, artifact_privacy)
    parts = await expand_visible_citation_parts(parts, surface="conversation_timeline")
    ui_messages = _build_timeline_from_parts(
        parts=parts,
        metrics=timeline.metrics,
        attachments=timeline.attachments,
        conversation_metadata=conversation.metadata,
        conversation_origin_type=conversation.origin_type,
        conversation_origin_metadata=conversation.origin_metadata,
        runs=timeline.runs,
        memory_recall_viewer_user_id=current_user.user_id,
        budget_warnings_by_part_id=budget_warnings,
        approval_states=await _timeline_approval_states(conversation_id, timeline.parts),
    )

    conversation_payload = _conversation_metadata_payload(conversation)
    conversation_payload["attention_status"] = _attention_status_from_active_markers(timeline.markers)

    return {
        "conversation": conversation_payload,
        "messages": ui_messages,
        "markers": [_conversation_marker_to_response(marker) for marker in timeline.markers],
    }


@router.get("/{conversation_id}/changes/stream", response_class=StreamingResponse, responses=SSE_RESPONSE)
async def stream_conversation_changes(
    conversation_id: Annotated[str, Path(description="The conversation ID")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_conversation_principal)],
):
    """Observe durable invalidations while visible, including when the conversation is idle.

    Reconnect starts with the current revision. This observer does not attach
    execution presence or cancel a producer when its browser disconnects.
    """
    await require_conversation_access(conversation_id, current_user.user_id)
    sse_lease = await acquire_sse_slot_or_503(
        tenant_id=current_user.tenant_name,
        user_id=current_user.user_id,
    )
    try:
        # Capture the hint before reading durable state so a concurrent commit
        # cannot disappear between the initial read and subscribing.
        cursor = await capture_conversation_stream_wake_cursor(conversation_id, tenant_id=current_user.tenant_name)
        revision = await conversation_revision(conversation_id)
        return create_sse_response(
            conversation_change_events(
                conversation_id,
                current_user.user_id,
                tenant_id=current_user.tenant_name,
                cursor=cursor,
                revision=revision,
            ),
            cancel_on_disconnect=False,
            sse_lease=sse_lease,
        )
    except BaseException:
        sse_lease.release()
        raise


@router.get("/{conversation_id}/stream", response_class=StreamingResponse, responses=CONVERSATION_STREAM_RESPONSES)
async def stream_conversation_updates(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
    poll_interval: Annotated[
        float,
        Query(
            ge=0.2,
            le=5.0,
            description="Seconds between durable timeline refresh checks while a run is active",
        ),
    ] = CONVERSATION_STREAM_DEFAULT_POLL_INTERVAL_SECONDS,
    cursor: Annotated[
        str | None,
        Query(
            description="Optional conversation stream cursor from a prior SSE event id",
        ),
    ] = None,
    last_event_id: Annotated[
        str | None,
        Header(alias="Last-Event-ID"),
    ] = None,
    watch_goal: Annotated[
        bool,
        Query(
            description="Keep the stream open while the conversation has an active goal, even when no run is active.",
        ),
    ] = False,
):
    """Stream durable conversation snapshots for refresh/reconnect recovery.

    The initial event always contains the current timeline, runs, and markers.
    If a run is still active, subsequent events are emitted whenever the
    persisted conversation state changes. Client disconnect only detaches this
    observer; it must not cancel the backing agent run.

    ``Last-Event-ID`` and ``cursor`` are accepted as reconnect hints. They do
    not request a partial replay; the recovery behavior is intentionally a full
    durable snapshot followed by changed snapshots while active.
    """
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
    )
    resume_cursor = cursor if cursor is not None else last_event_id
    resume_seq = (
        _validate_conversation_stream_resume_cursor(resume_cursor, conversation_id=conversation_id)
        if resume_cursor is not None
        else None
    )
    sse_lease = await acquire_sse_slot_or_503(
        tenant_id=current_user.tenant_name,
        user_id=current_user.user_id,
    )
    try:
        initial_snapshot = await _build_conversation_stream_snapshot(
            conversation_id,
            current_user.user_id,
        )
        event_generator = _conversation_stream_events(
            conversation_id,
            current_user.user_id,
            tenant_id=current_user.tenant_name,
            poll_interval=poll_interval,
            watch_goal=watch_goal,
            initial_snapshot=initial_snapshot,
            resume_cursor=resume_cursor,
            resume_seq=resume_seq,
        )
        return create_sse_response(
            _conversation_stream_wire_events(event_generator),
            cancel_on_disconnect=False,
            sse_lease=sse_lease,
        )
    except BaseException:
        sse_lease.release()
        raise


@router.patch(
    "/{conversation_id}/parts/{part_id}/feedback",
    response_model=ConversationPartFeedbackResponse,
)
async def update_conversation_part_feedback(
    payload: ConversationPartFeedbackRequest,
    conversation_id: str = Path(..., description="The conversation ID"),
    part_id: str = Path(..., description="The conversation part ID"),
    scope: Literal["visible", "tenant"] = Query(
        "visible",
        description="visible updates conversations the caller can edit; tenant requires admin or tenant-scope access",
    ),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> ConversationPartFeedbackResponse:
    """Set or clear thumbs feedback for an assistant message."""
    if scope == "tenant":
        await _require_tenant_scope_conversation_access(current_user)
        conversation = await ConversationService.get_conversation(conversation_id)
    else:
        conversation = await _require_conversation_mutation_access(
            conversation_id,
            current_user.user_id,
            required_access_level="editor",
        )

    if conversation is not None and scope == "tenant":
        # Import lazily to keep the generic conversations module independent
        # during router initialization while reusing Agent Lab's catalog policy.

        await agent_lab_sessions.require_writable_agent_lab_conversation(conversation)

    db = await get_database()
    part = await ConversationService.get_conversation_part(part_id, conversation_id=conversation_id)
    if part is None:
        raise HTTPException(status_code=404, detail=f"Conversation part {part_id} not found")
    if part.part_type != AGENT_TEXT_PART_TYPE:
        raise HTTPException(status_code=400, detail="Feedback can only be set on assistant messages")
    if not await ConversationService.is_visible_feedback_assistant_part(conversation_id, part_id):
        raise HTTPException(status_code=400, detail="Feedback can only be set on visible assistant messages")

    saved_definition = (
        await get_final_saved_agent_definition(conversation_id, part.call_id) if part.call_id is not None else None
    )
    feedback_updated_at = utc_now_naive() if payload.feedback is not None else None
    # ``bump_conversation_activity=False`` so a thumbs-up on an already-read
    # assistant message does not bump ``last_message_at`` and re-flag the
    # conversation as unread. ``replay_version`` still ticks under the
    # ``else`` branch in ``update_conversation_part`` so SSE clients pick
    # up the new feedback value.
    updated = await db.update_conversation_part(
        part_id,
        {
            "feedback": payload.feedback,
            "feedback_updated_at": feedback_updated_at,
        },
    )
    if updated is None:
        raise HTTPException(status_code=404, detail=f"Conversation part {part_id} not found")

    return ConversationPartFeedbackResponse(
        success=True,
        conversation_id=conversation_id,
        part_id=updated.id,
        feedback=updated.feedback,
        feedback_updated_at=_to_iso(updated.feedback_updated_at),
        saved_agent_definition=saved_definition,
    )


@router.delete(
    "/{conversation_id}/parts/{part_id}",
    status_code=204,
)
async def delete_conversation_messages_from_part(
    conversation_id: str = Path(..., description="The conversation ID"),
    part_id: str = Path(..., description="The user message part ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> None:
    """Remove a user message and every later message from the active timeline."""
    await _require_conversation_mutation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="editor",
    )

    part = await ConversationService.get_conversation_part(part_id, conversation_id=conversation_id)
    if (
        part is None
        or part.replaced_at is not None
        or part.part_type != "user"
        or not _is_visible_flat_message_part(part)
    ):
        raise HTTPException(status_code=404, detail=f"Conversation message {part_id} not found")

    try:
        admission = await try_acquire_request_lock(
            tenant_id=current_user.tenant_name,
            conversation_id=conversation_id,
            message_id=CONVERSATION_TURN_LOCK_MESSAGE,
            ttl_sec=300,
        )
    except RequestLockUnavailable as exc:
        raise HTTPException(503, "Conversation admission is unavailable; retry truncation later") from exc
    if admission is None:
        raise HTTPException(409, "Another turn is being submitted; retry truncation after admission completes")
    try:
        await cancel_active_runs_for_conversation(
            conversation_id,
            tenant=current_user.tenant_name,
            user_id=current_user.user_id,
            require_settled=True,
        )
        try:
            replaced_count, _ = await ConversationService.truncate_from_user_part(conversation_id, part_id)
        except ConversationTruncationBlocked as exc:
            raise HTTPException(409, str(exc)) from exc
        except RootTurnBusy as exc:
            raise HTTPException(
                409, "A conversation turn still owns the timeline; retry truncation after it settles"
            ) from exc
        except RootTurnAuthorityLost as exc:
            raise HTTPException(
                409, "Timeline ownership changed; reload the conversation and retry truncation"
            ) from exc
        except RootTurnAuthorityUnavailable as exc:
            raise HTTPException(503, "Timeline ownership is unavailable; retry truncation later") from exc
        if replaced_count == 0:
            raise HTTPException(
                409, "Conversation message was concurrently replaced; reload the conversation and retry"
            )
    finally:
        await admission.release()


@router.post(
    "/{conversation_id}/mark-read",
    response_model=ConversationMarkReadResponse,
)
async def mark_conversation_read(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> ConversationMarkReadResponse:
    """Stamp ``last_read_at = now()`` on a conversation owned by the caller.

    The blue-dot unread affordance compares ``last_read_at`` against the
    conversation's ``last_message_at`` — the column that bumps only on
    user-visible parts (user messages and top-level assistant text). Tool /
    sub-agent / system activity still bumps ``updated_at`` for sidebar sort,
    but does not flip a read conversation back to unread. Idempotent —
    calling twice just writes a newer timestamp. Returns 404 when the
    conversation does not exist or is not accessible.
    """
    stamped = await ConversationService.mark_read(
        conversation_id,
        current_user.user_id,
    )
    if stamped is None:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")
    return ConversationMarkReadResponse(
        id=conversation_id,
        last_read_at=stamped.isoformat(),
    )


@router.get(
    "/{conversation_id}/runs",
    response_model=ConversationRunListResponse,
)
async def list_conversation_runs(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
    status: ConversationRunStatus | None = Query(None, description="Optional run status filter"),
    limit: int = Query(50, ge=1, le=100, description="Number of runs to return"),
    offset: int = Query(0, ge=0, description="Number of runs to skip"),
) -> ConversationRunListResponse:
    """List durable execution lifecycle rows for a conversation."""
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
    )
    try:
        runs, total = await asyncio.gather(
            ConversationService.list_runs(
                conversation_id,
                status=status,
                limit=limit,
                offset=offset,
            ),
            ConversationService.count_runs(conversation_id, status=status),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return ConversationRunListResponse(
        runs=[conversation_run_to_response(run) for run in runs],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.get(
    "/{conversation_id}/runs/{run_id}",
    response_model=ConversationRunResponse,
)
async def get_conversation_run(
    conversation_id: str = Path(..., description="The conversation ID"),
    run_id: str = Path(..., description="The run ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> ConversationRunResponse:
    run = await read_accessible_run(run_id, current_user, conversation_id=conversation_id)
    return conversation_run_to_response(run)


async def read_accessible_run(
    run_id: str,
    current_user: AuthenticatedPrincipal,
    *,
    conversation_id: str | None = None,
) -> ConversationRunData:
    if conversation_id is not None:
        await require_conversation_access(conversation_id, current_user.user_id)
    run = await ConversationService.get_run(run_id)
    if run is None or (conversation_id is not None and run.conversation_id != conversation_id):
        raise HTTPException(status_code=404, detail=f"Conversation run {run_id} not found")
    if conversation_id is None:
        await require_conversation_access(run.conversation_id, current_user.user_id)
    return run


@router.get(
    "/{conversation_id}/runs/{run_id}/events",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": RUN_SSE_MEDIA}}},
)
async def stream_run_events(
    conversation_id: str,
    run_id: str,
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
    after: str | None = Query(None, max_length=256),
    last_event_id: Annotated[str | None, Header(alias="Last-Event-ID", max_length=256)] = None,
):
    """Replay retained public frames, then follow the same run across workers."""
    run = await read_accessible_run(run_id, current_user, conversation_id=conversation_id)
    return await create_run_event_stream(run, current_user, after=after, last_event_id=last_event_id)


async def create_run_event_stream(
    run: ConversationRunData,
    current_user: AuthenticatedPrincipal,
    *,
    after: str | None,
    last_event_id: str | None,
) -> StreamingResponse:
    from redis.exceptions import RedisError

    from app.endpoints.detached_stream import (
        detached_run_subscriber_attached,
        detached_run_subscriber_detached,
        detached_run_subscriber_refresh,
    )
    from app.endpoints.sse_event_shapes import stream_detached_event
    from framework.streaming.run_event_journal import RunEventJournal, RunReplayExpired
    from framework.utils.redis_pool import get_shared_redis

    conversation_id = run.conversation_id
    run_id = run.id
    if not run.root_call_id:
        raise HTTPException(status_code=404, detail="Conversation run not found")
    root = run.root_call_id
    if after is not None and last_event_id is not None and after != last_event_id:
        raise HTTPException(status_code=400, detail="Run event cursors disagree")
    redis = await get_shared_redis()
    if redis is None:
        raise HTTPException(status_code=503, detail="Run event storage is unavailable")
    journal = RunEventJournal(redis, current_user.tenant_name, conversation_id, root)
    try:
        offset = journal.parse_cursor(after if after is not None else last_event_id)
        finished = await journal.check_cursor(offset)
    except RunReplayExpired as exc:
        raise HTTPException(
            status_code=410, detail="Run event history expired. Read the conversation snapshot."
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except (RedisError, TimeoutError) as exc:
        raise HTTPException(status_code=503, detail="Run event storage is unavailable") from exc

    async def events():
        if finished:
            return
        token = await detached_run_subscriber_attached(root)

        async def renew(idle: bool) -> None:
            await detached_run_subscriber_refresh(root, token)
            if idle:
                current = await ConversationService.get_run(run_id)
                if current is None or current.status in {"completed", "cancelled", "failed"}:
                    raise RunReplayExpired()

        async def can_read() -> bool:
            return await verify_conversation_access(conversation_id, current_user.user_id)

        try:
            async for frame in journal.frames(offset, renew=renew, can_read=can_read):
                # The authorized route also identifies frames retained by older writers.
                yield {**frame, "run_id": run_id, "conversation_id": conversation_id}
        except (RedisError, TimeoutError, RunReplayExpired):
            yield stream_detached_event(root_call_id=root, conversation_id=conversation_id, reason="replay_unavailable")
        finally:
            await detached_run_subscriber_detached(root, token)

    lease = await acquire_sse_slot_or_503(tenant_id=current_user.tenant_name, user_id=current_user.user_id)
    return create_sse_response(events(), cancel_on_disconnect=False, sse_lease=lease, journaled=True)


@router.get(
    "/{conversation_id}/markers",
    response_model=ConversationMarkerListResponse,
)
async def list_conversation_markers(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
    kind: ConversationMarkerKind | None = Query(None, description="Optional marker kind filter"),
    state: ConversationMarkerState | None = Query("active", description="Optional marker state filter"),
    limit: int = Query(100, ge=1, le=200, description="Number of markers to return"),
    offset: int = Query(0, ge=0, description="Number of markers to skip"),
) -> ConversationMarkerListResponse:
    """List filterable inbox/action markers for a conversation."""
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
    )
    try:
        markers, total = await asyncio.gather(
            ConversationService.list_markers(
                conversation_id,
                user_id=current_user.user_id,
                kind=kind,
                state=state,
                limit=limit,
                offset=offset,
            ),
            ConversationService.count_markers(
                conversation_id,
                user_id=current_user.user_id,
                kind=kind,
                state=state,
            ),
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    return ConversationMarkerListResponse(
        markers=[_conversation_marker_to_response(marker) for marker in markers],
        total=total,
        limit=limit,
        offset=offset,
    )


@router.post(
    "/{conversation_id}/markers/{marker_id}/resolve",
    response_model=ConversationMarkerResponse,
)
async def resolve_conversation_marker(
    conversation_id: str = Path(..., description="The conversation ID"),
    marker_id: str = Path(..., description="The marker ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> ConversationMarkerResponse:
    """Resolve an action marker owned by or visible to the current user."""
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="editor",
    )
    marker = await ConversationService.get_marker(marker_id)
    if (
        marker is None
        or marker.conversation_id != conversation_id
        or (marker.user_id is not None and marker.user_id != current_user.user_id)
    ):
        raise HTTPException(status_code=404, detail=f"Conversation marker {marker_id} not found")

    resolved = await ConversationService.resolve_marker(marker_id)
    if resolved is None:
        raise HTTPException(status_code=404, detail=f"Conversation marker {marker_id} not found")
    return _conversation_marker_to_response(resolved)


@router.post(
    "/{conversation_id}/attention/dismiss",
    response_model=ConversationAttentionDismissResponse,
)
async def dismiss_conversation_attention(
    payload: ConversationAttentionDismissRequest,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> ConversationAttentionDismissResponse:
    """Dismiss visible conversation attention banners for the current user."""
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="editor",
    )

    resolved_markers = await ConversationService.resolve_attention_markers(
        conversation_id=conversation_id,
        user_id=current_user.user_id,
        marker_ids=payload.marker_ids,
    )
    if resolved_markers is None:
        raise HTTPException(status_code=404, detail="Conversation attention marker not found")

    return ConversationAttentionDismissResponse(
        markers=[_conversation_marker_to_response(marker) for marker in resolved_markers],
    )


@router.get("/{conversation_id}/llm-format", response_model=ConversationLlmFormatResponse)
async def get_conversation_llm_format(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_debug_principal),
) -> ConversationLlmFormatResponse:
    """
    Get conversation history in the exact format passed to the LLM.

    This endpoint returns the conversation messages exactly as they would be
    formatted and sent to the LLM, including:
    - System messages
    - User messages
    - Assistant messages with tool calls
    - Tool response messages

    Additionally, it reconstructs the conversation state at each turn to show
    what context was available when each message was generated.

    This is useful for debugging and understanding what context the LLM receives.

    Args:
        conversation_id: The unique conversation identifier

    Returns:
        Complete conversation debug information including:
        - Final conversation state (all messages)
        - Per-turn context (what was passed to agent for each message)
    """
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
    )

    conv_parts, llm_history, artifact_privacy = await asyncio.gather(
        ConversationService.get_conversation_parts(conversation_id, limit=None, omit_summarized_tool_output=True),
        Agent._rebuild_llm_history_from_parts(conversation_id, parent_call_id=None),
        load_artifact_privacy_context(conversation_id),
    )
    llm_messages = []
    for h in llm_history:
        role = h.get("role")
        role = getattr(role, "value", role)
        llm_messages.append(
            {
                "role": role,
                "content": h.get("content", ""),
                **({"tool_calls": h["tool_calls"]} if "tool_calls" in h else {}),
                **({"tool_call_id": h["tool_call_id"]} if "tool_call_id" in h else {}),
                **({"name": h["name"]} if "name" in h else {}),
            }
        )

    from framework.artifacts.child_drafts import withhold_artifact_drafts

    public_messages = withhold_artifact_drafts(
        public_model_messages(llm_messages, artifact_privacy), artifact_privacy.draft_ids, historical_snapshots=True
    )
    reconstruction_note = "Reconstructed from conversation_parts"
    if public_messages != llm_messages:
        reconstruction_note += (
            "; artifact-private payloads withheld from this public projection, not exact provider input"
        )
    # Provider messages above are diagnostic input evidence; these separate
    # assistant-part displays use only the authority saved on each response.
    conv_parts = withhold_drafts_from_parts(conv_parts, artifact_privacy)
    conv_parts = await expand_visible_citation_parts(conv_parts, surface="llm_format_part_display")
    raw_parts = [
        {
            "id": p.id,
            "part_type": p.part_type,
            "seq": p.seq,
            "content": p.content,
            "input_data": p.input_data,
            "call_id": p.call_id,
            "parent_call_id": p.parent_call_id,
            "tool_name": p.tool_name,
            "status": p.status,
            "enrichment_data": p.enrichment_data,
            "feedback": p.feedback,
            "feedback_updated_at": _to_iso(p.feedback_updated_at),
        }
        for p in conv_parts
    ]

    return ConversationLlmFormatResponse(
        conversation_id=conversation_id,
        source="conversation_parts",
        message_count=len(llm_messages),
        final_state=ConversationLlmFinalStateResponse(
            messages=[ConversationLlmMessageResponse(**message) for message in public_messages],
            note=reconstruction_note,
        ),
        raw_parts=[ConversationLlmRawPartResponse(**part) for part in raw_parts],
    )


@router.get(
    "/{conversation_id}/calls/{call_id}/request-snapshot",
    response_model=ConversationRequestSnapshotResponse,
)
async def get_conversation_call_request_snapshot(
    conversation_id: str = Path(..., description="The conversation ID"),
    call_id: str = Path(..., description="The provider call ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_debug_principal),
) -> ConversationRequestSnapshotResponse:
    """Return the stored provider request snapshot for one call."""
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
    )

    snapshot = await get_request_snapshot(call_id)
    if snapshot is None or snapshot.conversation_id != conversation_id:
        raise HTTPException(status_code=404, detail=f"Request snapshot for call {call_id} not found")
    payload = asdict(snapshot)
    payload["created_at"] = _to_iso(payload["created_at"])
    artifact_privacy = await load_artifact_privacy_context(conversation_id)
    if public_request_snapshot_payload(payload, artifact_privacy) is None:
        raise HTTPException(
            status_code=403,
            detail={
                "code": "artifact_private_snapshot_withheld",
                "message": "The exact request snapshot contains private artifact authoring payloads.",
            },
        )
    return ConversationRequestSnapshotResponse(
        conversation_id=conversation_id,
        call_id=call_id,
        source="llm_request_snapshots",
        snapshot=payload,
    )


@router.get("/{conversation_id}/trace", response_model=ConversationTraceResponse)
async def get_conversation_trace_view(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_debug_principal),
) -> ConversationTraceResponse:
    """Return joined request snapshots, usage, phase timings, and parts."""
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
    )

    return ConversationTraceResponse(**await get_conversation_trace(conversation_id))


@router.get("/{conversation_id}/context-usage/{call_id}", response_model=ConversationContextUsageDetailResponse)
async def get_conversation_context_usage_detail(
    conversation_id: str = Path(..., description="The conversation ID"),
    call_id: str = Path(..., description="The assistant execution call ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> ConversationContextUsageDetailResponse:
    """Return captured context detail with private items redacted.

    Agent Lab candidate conversations remain addressable by their ownership
    contract. Ordinary conversations must prove that the
    execution was explicitly captured with ``request.debug``.
    """
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
    )
    conversation = await ConversationService.get_conversation(conversation_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail=f"Conversation '{conversation_id}' not found")
    is_agent_lab_candidate = is_agent_lab_candidate_conversation(conversation)
    if getattr(conversation, "origin_type", None) == AGENT_LAB_ORIGIN_TYPE and not is_agent_lab_candidate:
        raise HTTPException(
            status_code=404,
            detail=f"Conversation '{conversation_id}' is not an Agent Lab candidate conversation",
        )

    db = await get_database()
    metrics = await db.get_execution_metrics(call_id)
    metric = next((item for item in metrics if item.conversation_id == conversation_id), None)
    if metric is None:
        raise HTTPException(status_code=404, detail=f"Context usage for call {call_id} not found")

    custom_metrics = metric.custom_metrics or {}
    if not is_agent_lab_candidate and custom_metrics.get(DEBUG_CAPTURE_METRIC_KEY) is not True:
        raise HTTPException(
            status_code=404,
            detail=f"Context usage for call {call_id} was not captured in debug mode",
        )
    summary = public_context_usage_from_metrics(custom_metrics)
    detail = context_usage_detail_from_metrics(custom_metrics)
    if summary is None or detail is None:
        raise HTTPException(status_code=404, detail=f"Context usage for call {call_id} not found")

    privacy_call_ids = [call_id]
    assistant_tool_call_ids_by_item: dict[int, tuple[list[str], bool]] = {}
    for category in detail["categories"]:
        for item in category["items"]:
            if item["source_type"] == "tool":
                tool_call_id = item["metadata"].get("tool_call_id")
                if isinstance(tool_call_id, str) and tool_call_id and tool_call_id == tool_call_id.strip():
                    privacy_call_ids.append(tool_call_id)
            elif item["source_type"] == "assistant":
                assistant_call_ids, invalid = _context_usage_assistant_call_ids(item)
                assistant_tool_call_ids_by_item[id(item)] = (assistant_call_ids, invalid)
                privacy_call_ids.extend(assistant_call_ids)
    privacy = await load_artifact_privacy_context(conversation_id, call_ids=list(dict.fromkeys(privacy_call_ids)))
    private_call_ids = privacy.private_result_call_ids | frozenset(privacy.producer_types)
    redactions: dict[str, dict[str, int]] = {}
    for category in detail["categories"]:
        for item in category["items"]:
            content = item["content"]
            stored_metadata = item["metadata"]
            scan_version = stored_metadata.get("_privacy_scan_version")
            scan_result = stored_metadata.get("_contains_sensitive_data")
            structured_secret = scan_result is True
            scan_state_invalid = (scan_version is None) != (scan_result is None) or (
                scan_version is not None
                and (
                    type(scan_version) is not int
                    or scan_version != CONTEXT_USAGE_PRIVACY_SCAN_VERSION
                    or type(scan_result) is not bool
                )
            )
            assistant_call_ids, assistant_call_ids_invalid = assistant_tool_call_ids_by_item.get(id(item), ([], False))
            assistant_arguments_private = bool(private_call_ids.intersection(assistant_call_ids))
            if scan_version is None and scan_result is None:
                structured_secret = context_usage_value_contains_sensitive_data(content) or any(
                    context_usage_value_contains_sensitive_data(value)
                    for value in _context_usage_json_segments(content)
                )
            metadata = {
                key: value
                for key, value in stored_metadata.items()
                if key not in {"_privacy_scan_version", "_contains_sensitive_data", "_assistant_tool_call_ids"}
            }
            item["metadata"] = metadata
            message = {"role": item["source_type"], "content": content}
            identity_keys = {"tool_call_id", "tool_use_id", "call_id"}
            present_identity_keys = identity_keys.intersection(metadata)
            private_result_identity_key = "tool_call_id" if item["source_type"] == "tool" else None
            identity_metadata_invalid = bool(
                present_identity_keys - ({private_result_identity_key} if private_result_identity_key else set())
            )
            if private_result_identity_key is not None and private_result_identity_key in metadata:
                message[private_result_identity_key] = metadata[private_result_identity_key]
            private_result = public_model_messages(message, privacy) != message
            private_result_identity = metadata.get(private_result_identity_key)
            missing_tool_identity = (
                private_result_identity_key is not None
                and privacy.private_result_call_ids
                and private_result_identity is None
            )
            if private_result_identity is not None and (
                not isinstance(private_result_identity, str)
                or not private_result_identity
                or private_result_identity != private_result_identity.strip()
            ):
                identity_metadata_invalid = True
            if item["source_type"] == "assistant" and assistant_call_ids_invalid:
                identity_metadata_invalid = True
            historical_snapshots = call_id in privacy.delegated_call_ids
            projected_content = withhold_artifact_drafts(
                content,
                privacy.draft_ids,
                historical_snapshots=historical_snapshots,
            )
            structured_draft_content = False
            for value in _context_usage_json_segments(content):
                if item["source_type"] == "assistant" and isinstance(value, list):
                    for tool_call in value:
                        if not isinstance(tool_call, dict) or not isinstance(tool_call.get("function"), dict):
                            continue
                        tool_call_id = tool_call.get("id")
                        call_is_delegated = isinstance(tool_call_id, str) and tool_call_id in privacy.delegated_call_ids
                        if (
                            withhold_artifact_drafts(
                                tool_call,
                                privacy.draft_ids,
                                historical_snapshots=call_is_delegated,
                            )
                            != tool_call
                        ):
                            structured_draft_content = True
                            break
                    if structured_draft_content:
                        break
                elif (
                    withhold_artifact_drafts(
                        value,
                        privacy.draft_ids,
                        historical_snapshots=historical_snapshots,
                    )
                    != value
                ):
                    structured_draft_content = True
                    break
            projected_metadata = withhold_artifact_drafts(
                metadata,
                privacy.draft_ids,
                historical_snapshots=historical_snapshots,
            )
            max_depth, max_items, max_string = _context_metadata_redaction_limits(metadata)
            redacted_metadata = redact_value(
                metadata,
                max_depth=max_depth,
                max_items=max_items,
                max_string=max_string,
            )
            if scan_state_invalid or identity_metadata_invalid or missing_tool_identity:
                reason = "unverified_provenance"
                explanation = "privacy provenance could not be verified"
            elif (
                private_result
                or assistant_arguments_private
                or projected_content != content
                or structured_draft_content
                or projected_metadata != metadata
            ):
                reason = "private_artifact"
                explanation = "private artifact data"
            elif (
                structured_secret
                or redact_text(content, max_chars=max(1, len(content))) != content
                or redacted_metadata != metadata
                or context_usage_value_contains_sensitive_data(item["label"])
            ):
                reason = "sensitive_data"
                explanation = "potential credential data"
            else:
                continue
            item["label"] = "Redacted context item"
            item["content"] = f"[Redacted: {explanation}.]"
            item["metadata"] = {"redaction_reason": reason}
            category_redactions = redactions.setdefault(category["id"], {})
            category_redactions[reason] = category_redactions.get(reason, 0) + 1

    # The stored detail includes separate item copies; never return an unprojected ordered view.
    detail["ordered_items"] = sorted(
        (item for category in detail["categories"] for item in category["items"]),
        key=lambda item: item["render_order"],
    )
    if redactions:
        logger.info(
            "Redacted captured response context",
            event="context_usage_items_redacted",
            data={"conversation_id": conversation_id, "call_id": call_id, "categories": redactions},
        )

    return ConversationContextUsageDetailResponse(
        conversation_id=conversation_id,
        call_id=call_id,
        source="execution_metrics.custom_metrics",
        summary=ConversationContextUsageSummaryResponse(**summary),
        detail=ConversationContextUsageDetailPayloadResponse(**detail),
    )


@router.delete("/{conversation_id}", status_code=204)
async def delete_conversation(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> None:
    """Delete a conversation with its messages, tool calls, and attachments.

    Execution metrics (token-spend / cost audit) are preserved with their
    conversation link nulled.
    """
    await require_conversation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="owner",
    )

    if not await ConversationService.delete_conversation(conversation_id):
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")


@router.patch("/{conversation_id}", response_model=ConversationMetadataResponse)
async def update_conversation(
    updates: ConversationUpdateRequest,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
) -> ConversationMetadataResponse:
    """Partially update conversation title, activity, or metadata.

    See :class:`ConversationUpdateRequest` for the request body contract. A
    supplied ``title`` is a manual title, protected from automatic refresh.
    """
    await _require_conversation_mutation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="owner",
    )

    await ConversationService.update_conversation(
        conversation_id,
        title=updates.title,
        is_active=updates.is_active,
        metadata=updates.metadata,
        return_updated=False,
    )
    conversation = await ConversationService.get_conversation(conversation_id, user_id=current_user.user_id)
    if conversation is None:
        raise HTTPException(status_code=404, detail=f"Conversation {conversation_id} not found")
    payload = _conversation_metadata_payload(conversation)
    payload["attention_status"] = await ConversationService.get_attention_status(conversation_id, current_user.user_id)
    return ConversationMetadataResponse(**payload)


def _goal_title_seed(snapshot: GoalSnapshot) -> str:
    criteria = sorted(
        snapshot.criteria,
        key=lambda criterion: (criterion.ordinal is None, criterion.ordinal or 0, criterion.id),
    )
    lines = [snapshot.goal.objective]
    if criteria:
        lines.extend(["", "Success criteria:", *[f"- {criterion.title}" for criterion in criteria]])
    return "\n".join(lines)
