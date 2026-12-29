# pyright: reportArgumentType=false
"""
Conversation Endpoints (canonical DB-backed UI view).

Multi-tenant aware: All endpoints require authentication and filter by tenant.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import date
from typing import Annotated, Literal

from fastapi import APIRouter, Body, Depends, HTTPException, Path, Query, Request, Security
from pydantic import BaseModel, ConfigDict, Field

from agentflow_core.app import agent_lab_sessions
from agentflow_core.app.agent_catalog import get_active_agent_catalog_entry, require_main_agent
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.conversation_access import require_conversation_access
from agentflow_core.app.conversations import root_turn
from agentflow_core.app.conversations.budget_warning_service import list_for_viewer as list_budget_warnings_for_viewer
from agentflow_core.app.conversations.timeline_service import is_visible_feedback_assistant_part
from agentflow_core.app.endpoints.artifact_response import ArtifactResponse, artifacts_to_responses
from agentflow_core.app.endpoints.cancellation import cancel_active_runs_for_conversation
from agentflow_core.app.endpoints.chat_message_persistence import reserve_seq_and_persist_user_message
from agentflow_core.app.endpoints.conversation_cursor import (
    conversation_cursor_context,
    decode_conversation_cursor,
    decode_message_seq_cursor,
    encode_conversation_cursor,
    encode_message_seq_cursor,
    message_seq_cursor_context,
)
from agentflow_core.app.endpoints.conversation_goals import router as conversation_goals_router
from agentflow_core.app.endpoints.conversation_inspection import router as conversation_inspection_router
from agentflow_core.app.endpoints.conversation_list_filters import (
    conversation_context_ref_filter,
    validate_owner_user_id_filter,
    validate_owner_user_ids_filter,
)
from agentflow_core.app.endpoints.conversation_markers import router as conversation_markers_router
from agentflow_core.app.endpoints.conversation_principal import (
    ConversationWriter,
    _require_conversation_api_access,
    get_conversation_principal,
)
from agentflow_core.app.endpoints.conversation_read_scope import resolve_conversation_read_visibility
from agentflow_core.app.endpoints.conversation_runs import router as conversation_runs_router
from agentflow_core.app.endpoints.conversation_streams import router as conversation_streams_router
from agentflow_core.app.endpoints.conversation_views import (
    _DATASET_CACHE_ID,
    AttentionStatusQuery,
    ConversationAccessLevelQuery,
    ConversationCachedResultItemsResponse,
    ConversationCachedResultResponse,
    ConversationCountsResponse,
    ConversationCreateRequest,
    ConversationCreateResponse,
    ConversationCursorSummary,
    ConversationDatasetPartialPeriods,
    ConversationDatasetResponse,
    ConversationGrantListResponse,
    ConversationGrantRequest,
    ConversationGrantResponse,
    ConversationInfoResponse,
    ConversationListResponse,
    ConversationMarkReadResponse,
    ConversationMessageCreateRequest,
    ConversationMessageListResponse,
    ConversationMessageResponse,
    ConversationPartFeedbackRequest,
    ConversationPartFeedbackResponse,
    ConversationSearchResponse,
    ConversationSummary,
    ConversationTimelineResponse,
    ConversationTitlesResponse,
    ConversationUpdateRequest,
    _attention_status_from_active_markers,
    _build_timeline_from_parts,
    _conversation_grant_response,
    _conversation_marker_to_response,
    _conversation_metadata_payload,
    _conversation_part_message_response,
    _conversation_summary_payload,
    _is_visible_flat_message_part,
    _require_conversation_mutation_access,
    _timeline_approval_states,
    _to_iso,
)
from agentflow_core.app.endpoints.execution_principal import bind_selected_scope_partition
from agentflow_core.app.endpoints.legacy_offset import DEPRECATED_OFFSET, legacy_offset
from agentflow_core.app.endpoints.principal_guards import (
    MACHINE_CONVERSATIONS_ALL_SCOPE,
    MACHINE_CONVERSATIONS_SCOPE,
    is_tenant_admin_principal,
    principal_has_scope,
    require_tenant_admin_principal,
)
from agentflow_core.app.endpoints.shared import (
    CALL_ID_MAX_LENGTH,
    CONVERSATION_ACCESS_MANAGED_GRANT_SOURCES,
    CONVERSATION_ACCESS_SHARE_GRANT_SOURCE,
    CONVERSATION_ACCESS_VISIBILITY_GRANT_SOURCE,
    conversation_access_policy_to_grants,
    require_conversation_agent_scope,
)
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.app.schemas.conversation_stream import ConversationMetadataResponse
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.markers import iter_artifact_markers
from agentflow_core.cancellation import cancel_call, wait_for_call_inactive
from agentflow_core.catalog.agent_catalog_service import agent_metadata_read_session
from agentflow_core.citations.egress import expand_visible_citation_parts
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.conversations.conversation_info_service import get_conversation_info
from agentflow_core.database.artifact_read_store import ArtifactReadStore
from agentflow_core.database.base import (
    AGENT_TEXT_PART_TYPE,
    CONVERSATION_DIRECT_SHARE_GRANT_SOURCE,
    CONVERSATION_ORIGIN_TYPES,
    CONVERSATION_OWNER_GRANT_SOURCE,
    EXPERIMENT_ORIGIN_TYPE,
    ConversationTruncationBlocked,
    validate_conversation_grant_values,
    validate_conversation_origin_type_filter,
)
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_pages import ConversationPageFilters, ConversationPagePosition
from agentflow_core.database.conversation_timeline_store import ConversationTimelineStore
from agentflow_core.database.job_control.root_turn_authority import RootTurnAuthorityUnavailable
from agentflow_core.dataset_store import DatasetUnavailableError, resolve_dataset
from agentflow_core.error_codes import ErrorCode
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.request_lock import (
    CONVERSATION_TURN_LOCK_MESSAGE,
    RequestLockUnavailable,
    try_acquire_request_lock,
)
from agentflow_core.execution.root_turn import RootTurnBusy
from agentflow_core.execution.runtime_partition import current_runtime_scope_partition
from agentflow_core.execution_contract import RootTurnAuthorityLost
from agentflow_core.first_party.builtins.cached_result import read_visible_cached_tool_result
from agentflow_core.guardrails.review import index_runs_by_message_id
from agentflow_core.identity.display import load_principal_displays
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.llm_parameter_receipts import get_final_saved_agent_definition
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.tracing import tag_span
from agentflow_core.security.redaction import redact_text
from agentflow_core.streaming.artifact_draft_projection import (
    load_artifact_privacy_context,
    withhold_drafts_from_parts,
)
from agentflow_core.tools.result_summarizers import cached_result_items
from agentflow_core.utils.async_tasks import bounded_gather
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.decimal_format import canonical_decimal
from agentflow_core.utils.kwargs_utils import build_call_id

logger = get_logger()

CONVERSATION_GUARDRAIL_REVIEW_RUN_LIMIT = 500
COMPARE_VARIANT_SETTLE_WAIT_SECONDS = 1.0
COMPARE_VARIANT_SETTLE_POLL_INTERVAL_SECONDS = 0.05


async def _require_tenant_scope_conversation_access(current_user: AuthenticatedPrincipal) -> None:
    detail = f"Listing conversations across users requires {MACHINE_CONVERSATIONS_ALL_SCOPE} or tenant admin scope."
    if principal_has_scope(current_user, MACHINE_CONVERSATIONS_ALL_SCOPE):
        return
    if await is_tenant_admin_principal(current_user, detail=detail):
        return
    raise ApiError(403, ErrorCode.CONVERSATION_TENANT_ACCESS_REQUIRED, detail)


async def _reject_unknown_agent_filter_first(agent_id: str | None) -> None:
    """Keep the agent filter's error ahead of a later filter-validation error.

    The agent filter is validated on the read lease, after the lease-free checks. A request
    that also fails one of those checks still reports its unknown agent first, as it did when
    the agent was validated up front; only that already-failing request pays this lookup.
    """
    if agent_id is not None:
        await get_active_agent_catalog_entry(agent_id)


async def _conversation_agent_id_or_default(agent_id: str | None) -> str:
    """Return a canonical DB agent id for conversation persistence."""
    if agent_id is not None:
        await get_active_agent_catalog_entry(agent_id)
        return agent_id

    agent = await require_main_agent()
    default_agent_id = getattr(agent, "_db_agent_id", None)
    if not isinstance(default_agent_id, str) or not default_agent_id or default_agent_id != default_agent_id.strip():
        raise ApiError(
            503,
            ErrorCode.AGENT_REGISTRY_UNAVAILABLE,
            "MainAgent database id must be available before conversation persistence.",
        )
    return default_agent_id


# Router with authentication required for all routes
router = APIRouter(
    prefix="/conversations",
    tags=["conversations"],
    dependencies=[Depends(bind_selected_scope_partition)],
)


@router.post("", response_model=ConversationCreateResponse)
async def create_conversation(
    payload: ConversationCreateRequest,
    current_user: AuthenticatedPrincipal = ConversationWriter,
) -> ConversationCreateResponse:
    """Create a conversation row explicitly.

    Chat still lazily creates conversations, but SDKs and integrations need a
    concrete persisted conversation handle for multi-turn setup and title/state
    operations before the first message is sent.
    """
    try:
        if payload.origin_type not in CONVERSATION_ORIGIN_TYPES:
            raise ApiError(
                400, ErrorCode.CONVERSATION_ORIGIN_INVALID, f"Unsupported origin_type: {payload.origin_type}"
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
        metadata = _conversation_metadata_payload(conversation)
        # Shared tenant settings omit the user ID. Report ownership explicitly so
        # the client can send the first message without inferring it from settings.
        if metadata["access_level"] is None and metadata["owner_user_id"] == current_user.user_id:
            metadata["access_level"] = "owner"
        return ConversationCreateResponse(
            conversation=metadata,
            created=created,
        )
    except ValueError as e:
        raise ApiError(400, ErrorCode.CONVERSATION_CREATE_INVALID, str(e)) from e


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
    current_user: AuthenticatedPrincipal = ConversationWriter,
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
        raise ApiError(400, ErrorCode.CONVERSATION_GRANT_INVALID, str(e)) from e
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
        raise ApiError(400, ErrorCode.CONVERSATION_GRANT_INVALID, str(e)) from e
    return _conversation_grant_response(grant)


@router.delete("/{conversation_id}/grants/{grant_id}", status_code=204)
async def revoke_conversation_grant(
    conversation_id: str = Path(..., description="The conversation ID"),
    grant_id: str = Path(..., description="The grant ID"),
    current_user: AuthenticatedPrincipal = ConversationWriter,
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
        raise ApiError(404, ErrorCode.CONVERSATION_GRANT_NOT_FOUND, f"Conversation grant {grant_id} not found")
    if grant.grant_source == CONVERSATION_OWNER_GRANT_SOURCE or grant.access_level == "owner":
        raise ApiError(
            400, ErrorCode.CONVERSATION_OWNER_GRANT_REQUIRED, "Owner grants cannot be revoked through direct-share APIs"
        )
    if not await ConversationService.revoke_grant(conversation_id, grant_id):
        raise ApiError(404, ErrorCode.CONVERSATION_GRANT_NOT_FOUND, f"Conversation grant {grant_id} not found")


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
    title_query: Annotated[
        str | None, Query(min_length=1, max_length=255, description="Literal case-insensitive title substring")
    ] = None,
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
        raise ApiError(400, ErrorCode.CONVERSATION_OFFSET_UNSUPPORTED, "offset is not supported; use cursor pagination")
    if topic_id is not None and scope != "tenant":
        raise ApiError(400, ErrorCode.CONVERSATION_TOPIC_SCOPE_REQUIRED, "Topic filters require tenant scope")
    try:
        owner_user_id = validate_owner_user_id_filter(owner_user_id)
        validated_owner_user_ids = validate_owner_user_ids_filter(owner_user_ids)
        if owner_user_id is not None and validated_owner_user_ids is not None:
            raise ApiError(
                400,
                ErrorCode.CONVERSATION_OWNER_FILTER_CONFLICT,
                "Use either owner_user_id or owner_user_ids, not both",
            )
        validate_conversation_origin_type_filter(origin_type)
        validate_conversation_origin_type_filter(exclude_origin_type, field_name="exclude_origin_type")
    except ValueError as exc:
        raise ApiError(400, ErrorCode.CONVERSATION_FILTER_INVALID, str(exc)) from exc
    try:
        context_ref_filter = conversation_context_ref_filter(
            ref_system=context_ref_system,
            ref_type=context_ref_type,
            ref_id=context_ref_id,
            relationship=context_ref_relationship,
        )
        if created_from is not None and created_before is not None and created_from >= created_before:
            raise ApiError(422, ErrorCode.CONVERSATION_DATE_RANGE_INVALID, "created_before must be after created_from")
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
        title_query=title_query,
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
            raise ApiError(
                403,
                ErrorCode.CONVERSATION_TENANT_MISMATCH,
                "Conversation scope does not match the authenticated tenant.",
            ) from exc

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
    request: Request,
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
        raise ApiError(
            400,
            ErrorCode.CONVERSATION_UNREAD_COUNT_UNSUPPORTED,
            "unread filter is not supported for aggregate conversation counts",
        )
    # Tenant-scope M2M callers may carry only the all-conversations scope, so branch before user-scope auth.
    if scope == "tenant":
        await _require_tenant_scope_conversation_access(current_user)
    else:
        _require_conversation_api_access(current_user)
    visibility = (
        await resolve_conversation_read_visibility(request, current_user, policy_only=True)
        if scope == "tenant"
        else None
    )
    try:
        validate_conversation_origin_type_filter(origin_type)
        validate_conversation_origin_type_filter(exclude_origin_type, field_name="exclude_origin_type")
        try:
            context_ref_filter = conversation_context_ref_filter(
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
                **({"visibility": visibility} if visibility is not None else {}),
            )
    except ValueError as exc:
        raise ApiError(400, ErrorCode.CONVERSATION_FILTER_INVALID, str(exc)) from exc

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
        raise ApiError(400, ErrorCode.CONVERSATION_SEARCH_QUERY_EMPTY, "Search query cannot be blank")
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
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {conversation_id} not found")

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
            raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, "Conversation not found")
    info = await get_conversation_info(conversation_id)
    if info is None:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, "Conversation not found")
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
    request: Request,
    conversation_id: Annotated[str, Path(description="The conversation ID")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_conversation_principal)],
    scope: Annotated[Literal["visible", "tenant"], Query()] = "visible",
    limit: Annotated[int, Query(ge=1, le=500, description="Most artifacts to return, oldest first")] = 500,
) -> list[ArtifactResponse]:
    """List the conversation's published artifacts in creation order."""
    if scope == "tenant":
        await require_tenant_admin_principal(current_user, detail="Tenant admin permission required")
        visibility = await resolve_conversation_read_visibility(request, current_user, policy_only=True)
        if (
            await ConversationService.get_conversation(
                conversation_id, **({"visibility": visibility} if visibility is not None else {})
            )
            is None
        ):
            raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, "Conversation not found")
    else:
        await require_conversation_access(conversation_id, current_user.user_id)
    return await artifacts_to_responses(
        await ArtifactService.list_listed_conversation_artifacts(conversation_id, limit=limit)
    )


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
    settled = await bounded_gather(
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
    current_user: AuthenticatedPrincipal = ConversationWriter,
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
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {conversation_id} not found")

    try:
        sibling_root_call_ids, parts_replaced, writer = await ConversationService.select_compare_variant(
            conversation_id, payload.root_call_id, selector_user_id=current_user.user_id
        )
    except RootTurnAuthorityLost as exc:
        raise ApiError(
            409,
            ErrorCode.CONVERSATION_COMPARE_RESPONSE_UNAVAILABLE,
            "Selected compare response is no longer available.",
        ) from exc
    except ValueError as exc:
        raise ApiError(
            404,
            ErrorCode.CONVERSATION_COMPARE_VARIANT_NOT_FOUND,
            f"No compare variant {payload.root_call_id!r} in conversation {conversation_id}.",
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


router.include_router(conversation_goals_router)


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

    try:
        result = await read_visible_cached_tool_result(conversation_id, cache_id)
    except ToolError as error:
        raise ApiError(404, ErrorCode.CONVERSATION_CACHED_RESULT_NOT_FOUND, error.message) from error
    if result is None:
        raise ApiError(404, ErrorCode.CONVERSATION_CACHED_RESULT_NOT_FOUND, "Cached result not found")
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

    try:
        result = await read_visible_cached_tool_result(conversation_id, cache_id)
    except ToolError as error:
        raise ApiError(404, ErrorCode.CONVERSATION_CACHED_RESULT_NOT_FOUND, error.message) from error
    items = cached_result_items(result.tool_name, result.value) if result is not None else None
    if items is None:
        raise ApiError(404, ErrorCode.CONVERSATION_CACHED_RESULT_ITEMS_NOT_FOUND, "Cached result items not found")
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
        raise ApiError(404, ErrorCode.CONVERSATION_DATASET_NOT_FOUND, "Dataset not found")
    try:
        resolved = await resolve_dataset(conversation_id, cache_id)
    except DatasetUnavailableError as exc:
        raise ApiError(422, ErrorCode.CONVERSATION_DATASET_UNAVAILABLE, redact_text(str(exc))) from exc
    if resolved is None:
        raise ApiError(404, ErrorCode.CONVERSATION_DATASET_NOT_FOUND, "Dataset not found")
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
    request: Request,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_conversation_principal),
    limit: int = Query(50, ge=1, le=500, description="Number of messages to return"),
    offset: int = Query(0, ge=0, deprecated=True, description=DEPRECATED_OFFSET),
    cursor: str | None = Query(None, min_length=1, max_length=4096, description="next_cursor of the previous page"),
) -> ConversationMessageListResponse:
    """List flat user/assistant messages for SDK conversation history, oldest first."""
    await require_conversation_access(conversation_id, current_user.user_id)
    skip = legacy_offset(offset, cursor)
    context = message_seq_cursor_context(request, current_user, conversation_id)
    after_seq = decode_message_seq_cursor(cursor, context=context)
    (message_parts, total), runs, artifact_privacy = await asyncio.gather(
        ConversationService.list_conversation_message_parts(
            conversation_id, limit=limit + 1, after_seq=after_seq, legacy_offset=skip
        ),
        ConversationService.list_runs(conversation_id, limit=CONVERSATION_GUARDRAIL_REVIEW_RUN_LIMIT),
        load_artifact_privacy_context(conversation_id),
    )
    next_cursor = (
        encode_message_seq_cursor(message_parts[limit - 1].seq, context=context) if len(message_parts) > limit else None
    )
    message_parts = await expand_visible_citation_parts(
        withhold_drafts_from_parts(message_parts[:limit], artifact_privacy), surface="conversation_messages"
    )
    runs_by_message_id = index_runs_by_message_id(runs)
    messages = [
        message
        for part in message_parts
        if (message := _conversation_part_message_response(part, runs_by_message_id=runs_by_message_id)) is not None
    ]
    return ConversationMessageListResponse(
        messages=messages, total=total, limit=limit, offset=skip, next_cursor=next_cursor
    )


@router.post(
    "/{conversation_id}/messages",
    response_model=ConversationMessageResponse,
)
async def add_conversation_message(
    payload: ConversationMessageCreateRequest,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = ConversationWriter,
) -> ConversationMessageResponse:
    """Append a manual user message to a conversation."""
    await _require_conversation_mutation_access(
        conversation_id,
        current_user.user_id,
        required_access_level="editor",
    )
    tag_span("conversation_id", conversation_id)

    message_id = payload.message_id or build_call_id("msg")
    await reserve_seq_and_persist_user_message(
        conversation_id=conversation_id,
        content=payload.content,
        message_id=message_id,
        extra_metadata=payload.metadata,
        log_label="manual conversation",
    )
    part = await ConversationService.get_conversation_part(message_id)
    response = _conversation_part_message_response(part)
    if response is None:
        raise ApiError(500, ErrorCode.CONVERSATION_MESSAGE_CREATE_FAILED, "Failed to create conversation message")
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
        ConversationTimelineStore(db).get_conversation_timeline_data(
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
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, detail)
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

    # The marker carries identity, while the current title and status belong to the saved instance.
    cards = [
        (message, match["artifact_id"], match["artifact_type"])
        for message in ui_messages
        if message.get("role") == "assistant" and isinstance(message.get("content"), str)
        for match in iter_artifact_markers(message["content"])
        if match["stream_status"] == "complete" and match["renderable"] == "true"
    ]
    slats = await ArtifactReadStore(db).slat_metadata(conversation_id, {id_ for _, id_, _ in cards})
    for message, id_, kind in cards:
        if slat := slats.get((id_, kind)):
            message.setdefault("artifact_refs", []).append({"artifact_id": id_, "artifact_type": kind, **slat})

    conversation_payload = _conversation_metadata_payload(conversation)
    conversation_payload["attention_status"] = _attention_status_from_active_markers(timeline.markers)

    return {
        "conversation": conversation_payload,
        "messages": ui_messages,
        "markers": [_conversation_marker_to_response(marker) for marker in timeline.markers],
    }


router.include_router(conversation_streams_router)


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
    current_user: AuthenticatedPrincipal = ConversationWriter,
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
        raise ApiError(404, ErrorCode.CONVERSATION_PART_NOT_FOUND, f"Conversation part {part_id} not found")
    if part.part_type != AGENT_TEXT_PART_TYPE:
        raise ApiError(
            400, ErrorCode.CONVERSATION_FEEDBACK_TARGET_INVALID, "Feedback can only be set on assistant messages"
        )
    if not await is_visible_feedback_assistant_part(conversation_id, part_id):
        raise ApiError(
            400,
            ErrorCode.CONVERSATION_FEEDBACK_TARGET_INVALID,
            "Feedback can only be set on visible assistant messages",
        )

    saved_definition = (
        await get_final_saved_agent_definition(conversation_id, part.call_id) if part.call_id is not None else None
    )
    feedback_updated_at = utc_now_aware() if payload.feedback is not None else None
    # ``bump_conversation_activity=False`` so a thumbs-up on an already-read
    # assistant message does not bump ``last_message_at`` and re-flag the
    # conversation as unread. ``replay_version`` still ticks under the
    # ``else`` branch in ``update_conversation_part`` so SSE clients pick
    # up the new feedback value.
    updated = await ConversationPartStore(db).update_conversation_part(
        part_id,
        {
            "feedback": payload.feedback,
            "feedback_updated_at": feedback_updated_at,
        },
    )
    if updated is None:
        raise ApiError(404, ErrorCode.CONVERSATION_PART_NOT_FOUND, f"Conversation part {part_id} not found")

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
    current_user: AuthenticatedPrincipal = ConversationWriter,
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
        raise ApiError(404, ErrorCode.CONVERSATION_PART_NOT_FOUND, f"Conversation message {part_id} not found")

    try:
        admission = await try_acquire_request_lock(
            tenant_id=current_user.tenant_name,
            conversation_id=conversation_id,
            message_id=CONVERSATION_TURN_LOCK_MESSAGE,
            ttl_sec=300,
        )
    except RequestLockUnavailable as exc:
        raise ApiError(
            503,
            ErrorCode.REQUEST_COORDINATION_UNAVAILABLE,
            "Conversation admission is unavailable; retry truncation later",
        ) from exc
    if admission is None:
        raise ApiError(
            409, ErrorCode.TURN_IN_FLIGHT, "Another turn is being submitted; retry truncation after admission completes"
        )
    try:
        await cancel_active_runs_for_conversation(
            conversation_id,
            tenant=current_user.tenant_name,
            user_id=current_user.user_id,
            require_settled=True,
        )
        try:
            replaced_count, _ = await root_turn.truncate_from_user_part(conversation_id, part_id)
        except ConversationTruncationBlocked as exc:
            raise ApiError(409, ErrorCode.CONVERSATION_TRUNCATION_BLOCKED, str(exc)) from exc
        except RootTurnBusy as exc:
            raise ApiError(
                409,
                ErrorCode.TURN_IN_FLIGHT,
                "A conversation turn still owns the timeline; retry truncation after it settles",
            ) from exc
        except RootTurnAuthorityLost as exc:
            raise ApiError(
                409,
                ErrorCode.CONVERSATION_TIMELINE_OWNERSHIP_CHANGED,
                "Timeline ownership changed; reload the conversation and retry truncation",
            ) from exc
        except RootTurnAuthorityUnavailable as exc:
            raise ApiError(
                503,
                ErrorCode.CONVERSATION_TIMELINE_UNAVAILABLE,
                "Timeline ownership is unavailable; retry truncation later",
            ) from exc
        if replaced_count == 0:
            raise ApiError(
                409,
                ErrorCode.CONVERSATION_MESSAGE_REPLACED,
                "Conversation message was concurrently replaced; reload the conversation and retry",
            )
    finally:
        await admission.release()


@router.post(
    "/{conversation_id}/mark-read",
    response_model=ConversationMarkReadResponse,
)
async def mark_conversation_read(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = ConversationWriter,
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
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {conversation_id} not found")
    return ConversationMarkReadResponse(
        id=conversation_id,
        last_read_at=stamped.isoformat(),
    )


router.include_router(conversation_runs_router)


router.include_router(conversation_markers_router)


router.include_router(conversation_inspection_router)


@router.delete("/{conversation_id}", status_code=204)
async def delete_conversation(
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = ConversationWriter,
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
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {conversation_id} not found")


@router.patch("/{conversation_id}", response_model=ConversationMetadataResponse)
async def update_conversation(
    updates: ConversationUpdateRequest,
    conversation_id: str = Path(..., description="The conversation ID"),
    current_user: AuthenticatedPrincipal = ConversationWriter,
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
        archived=None if updates.is_active is None else not updates.is_active,
        metadata=updates.metadata,
        return_updated=False,
    )
    conversation = await ConversationService.get_conversation(conversation_id, user_id=current_user.user_id)
    if conversation is None:
        raise ApiError(404, ErrorCode.CONVERSATION_NOT_FOUND, f"Conversation {conversation_id} not found")
    payload = _conversation_metadata_payload(conversation)
    payload["attention_status"] = await ConversationService.get_attention_status(conversation_id, current_user.user_id)
    return ConversationMetadataResponse(**payload)
