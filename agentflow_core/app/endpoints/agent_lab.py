"""Agent Lab endpoints.

Agent Lab is a lightweight comparison surface over existing AgentFlow conversations:
one parent experiment conversation stores the selected candidates and one candidate
conversation per candidate stores that candidate's normal persisted response history.
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
import hashlib
import json
from typing import Annotated, Any, Literal, cast
import uuid

from fastapi import APIRouter, BackgroundTasks, Body, Depends, HTTPException, Path, Query, Request, status
from fastapi.responses import JSONResponse
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field

from agentflow_core.agent_lab.conversations import (
    AGENT_LAB_CANDIDATE_ID_KEY,
    AGENT_LAB_CANDIDATES_KEY,
    AGENT_LAB_EXPERIMENT_ID_KEY,
    AGENT_LAB_METADATA_KEY,
)
from agentflow_core.agent_lab.tool_behavior import stored_tool_behavior
from agentflow_core.agents.agent_lab_source_changes import (
    SourceChangeConflict,
    source_change_replay,
    source_changes_for_session,
)
from agentflow_core.app import agent_lab_sessions
from agentflow_core.app.agent_lab.agent_lab_candidate_writes import (
    AgentLabCandidateConflict,
    lock_candidate_configuration,
    write_seed_history,
)
from agentflow_core.app.agent_lab.agent_lab_reads import source_turn_tool_errors
from agentflow_core.app.agent_lab_draft_setup import resolve_draft
from agentflow_core.app.agent_lab_job_admission import enqueue_lane_in_session
from agentflow_core.app.agent_lab_lane_runtime import request_lane_publication, request_owned_lab_response
from agentflow_core.app.agent_lab_promotion import create_improved_agent, source_change_result
from agentflow_core.app.agent_lab_response_writes import write_response
from agentflow_core.app.agent_lab_sessions import (
    AgentLabExperimentCandidate,
    AgentLabStoredCandidate,
    AgentLabStoredMessageResponse,
)
from agentflow_core.app.agent_lab_winner import require_evaluated_lab_winner
from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import AGENT_AUTHOR, CALLER_OWNED, RESOURCE_ACCESS, authorize
from agentflow_core.app.candidate_config import resolve_candidate_overrides
from agentflow_core.app.candidate_setup import ResolvedSetup, require_promotable_setup
from agentflow_core.app.endpoints.agent_assignment_routes import load_configurable_agent_config
from agentflow_core.app.endpoints.agent_lab_dispatch import stored_dispatch_fingerprint
from agentflow_core.app.endpoints.agent_lab_evidence import _build_agent_lab_recommendation_evidence
from agentflow_core.app.endpoints.agent_lab_models import (
    AgentLabPromotedAgent,
    AgentLabPromotionRequest,
    AgentLabProposalApprovalRequest,
    AgentLabProposalUpdateRequest,
    AgentLabRecommendationRequest,
    AgentLabRetryMessageResponseRequest,
    AgentLabSeedAudit,
    AgentLabUpdateCandidateOverridesRequest,
    AgentLabUpdateMessageResponse,
    AgentLabUpdateMessageResponseRequest,
    require_recommendation_seed,
)
from agentflow_core.app.endpoints.agent_lab_seed import (
    AgentLabSeed,
    AgentLabSeedRequest,
    load_agent_lab_seed,
    record_seed_read,
)
from agentflow_core.app.endpoints.agent_lab_session_state import (
    _DEFAULT_AGENT_LAB_TITLE,
    _DEFAULT_CONVERSATION_TITLE,
    _MAX_CANDIDATES,
    _MIN_CANDIDATES,
    _TITLE_MAX_CHARS,
    _TITLE_MODE_AUTO,
    _TITLE_MODE_MANUAL,
    AgentLabCandidate,
    AgentLabCandidateListResponse,
    AgentLabCandidateMutationRequest,
    AgentLabCreateMessageRequest,
    AgentLabCreateMessageResponse,
    AgentLabCreateSessionRequest,
    AgentLabMessage,
    AgentLabMessagePage,
    AgentLabMessageResponse,
    AgentLabSession,
    AgentLabSessionListResponse,
    AgentLabSessionPageResponse,
    _agent_lab_candidates,
    _agent_lab_list_title,
    _agent_lab_metadata,
    _candidate_change_metadata,
    _candidate_with_next_slot_id,
    _commit_agent_lab_candidate_change,
    _conversation_to_session,
    _create_agent_lab_candidate_conversation,
    _create_seeded_agent_lab_message,
    _created_agents_for_session,
    _iso,
    _persist_agent_lab_message,
    _proposal_with_effective_config,
    _require_configurable_agent_lab_session,
    _resolve_candidates,
    _schedule_agent_lab_title_generation,
    _seed_candidate_id,
    _session_message_parts_for_mutation,
    _session_messages,
    _stored_candidate_payload,
    _stored_message_id,
    _stored_message_response_payload,
    require_agent_lab_session,
)
from agentflow_core.app.endpoints.attachment_access import gather_authorized_attachment_metadata_by_file_id
from agentflow_core.app.endpoints.attachments import AttachmentFileMetadataResponse, _attachment_file_metadata_response
from agentflow_core.app.endpoints.conversation_cursor import (
    conversation_cursor_context,
    decode_conversation_cursor,
    encode_conversation_cursor,
)
from agentflow_core.app.endpoints.execution_principal import get_execution_principal
from agentflow_core.app.endpoints.knowledge_base_scope import bind_knowledge_base_scope_authority
from agentflow_core.app.endpoints.legacy_offset import DEPRECATED_OFFSET, legacy_offset
from agentflow_core.app.endpoints.principal_guards import (
    require_tenant_admin_principal,
    require_user_principal,
)
from agentflow_core.app.endpoints.shared import (
    AgentRuntimeOverrides,
    RecordedAgentRuntimeOverrides,
)
from agentflow_core.app.evaluation_tool_behavior import available_mock_tool_page, validate_saved_tool_mocks
from agentflow_core.app.middleware.auth import get_current_principal, security
from agentflow_core.artifacts.json_contract import canonical_json_hash
from agentflow_core.catalog.agent_tool_assignment_service import get_active_agent_tool_counts
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.database import row_mapping
from agentflow_core.database.agent_lab_rows import (
    read_lab_message_part,
    replace_conversation_metadata,
)
from agentflow_core.database.base import (
    AGENT_LAB_ORIGIN_TYPE,
    ConversationData,
)
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_pages import ConversationPageFilters, ConversationPagePosition
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.agent_lab_source_change import AgentLabSourceApplyIntent
from agentflow_core.evals.evaluation_lab import (
    AgentLabPromotionEvidence,
    EvaluationLabSource,
)
from agentflow_core.evals.regression import ProductRunReceipt, product_scoring_receipt
from agentflow_core.evals.tool_behavior import (
    ToolBehavior,
    tool_contract_hash,
    tool_output_schema,
)
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.execution.scoped_runtime import capture_runtime_model_policy_overlay
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.listing_cursor import decode_named_cursor, encode_named_cursor
from agentflow_core.llm.llm_config import (
    LLM_CONFIG_KEYS,
)
from agentflow_core.models.agent_lab_recommendations import (
    AgentLabAutoState,
    AgentLabRecommendationAttempt,
    AgentLabRecommendationHistory,
    AgentLabStoredProposal,
)
from agentflow_core.models.candidate_config_overrides import (
    CandidateConfigOverrides,
    RecordedSetup,
    candidate_resource_overrides,
    recorded_setup,
    request_settings,
)
from agentflow_core.observability import runtime_events
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.tools.tool import Tool
from agentflow_core.utils.db_session import write_scope
from agentflow_core.utils.invariants import present
from agentflow_core.workers import agent_lab_dispatch_jobs
from agentflow_core.workers.agent_lab_recommendation_jobs import (
    enqueue_agent_lab_recommendation,
    expire_agent_lab_recommendation_if_stale,
    recommendation_job_id,
    remove_agent_lab_recommendation_evidence,
)
from agentflow_core.workers.agent_lab_recommendations import (
    agent_lab_auto_state,
    recommendation_history,
    update_agent_lab_auto_state,
)

logger = get_logger()

_CANDIDATES_DETAIL = "A signed-in user is required to configure Lab candidates."
_CREATE_AGENTS_DETAIL = "A signed-in user is required to create or change agents."
# Candidate routes also require the caller to be the candidate agent's creator or an admin.
_CANDIDATE_EDITOR = authorize(AGENT_AUTHOR, detail=_CANDIDATES_DETAIL, principal=Depends(get_current_principal))
_AGENT_CREATOR = authorize(AGENT_AUTHOR, detail=_CREATE_AGENTS_DETAIL, principal=Depends(get_current_principal))
_BY_RESOURCE = [authorize(RESOURCE_ACCESS)]
_BY_CALLER = [authorize(CALLER_OWNED)]

router = APIRouter(prefix="/agent-lab", tags=["Agent Lab"])


async def _persist_current_agent_lab_message(
    conversation: ConversationData,
    *,
    message_id: str,
    prompt: str,
    stored_responses: list[AgentLabStoredMessageResponse],
    attachments: list[AttachmentFileMetadataResponse],
    principal: AuthenticatedPrincipal | None = None,
    request_id: str | None = None,
    request_claims: list[agent_lab_dispatch_jobs.RequestLaneClaim] | None = None,
    tool_behavior: ToolBehavior | None = None,
) -> AgentLabMessage:
    try:
        async with write_scope(await get_database(), None) as session:  # Boundary: notification follows commit.
            await lock_candidate_configuration(session, conversation)
            submission = None
            if principal is not None:
                submission = {
                    "actor": principal.user_id,
                    **({"request_id": request_id} if request_id is not None else {}),
                    "sha256": hashlib.sha256(
                        json.dumps(
                            {
                                "message": prompt,
                                "attachment_ids": [a.file_id for a in attachments],
                                **(
                                    {"tool_behavior": tool_behavior.model_dump(mode="json")}
                                    if tool_behavior is not None
                                    else {}
                                ),
                            },
                            sort_keys=True,
                            separators=(",", ":"),
                        ).encode()
                    ).hexdigest(),
                }
                existing = await read_lab_message_part(session, message_id, conversation.id)
                if existing is not None:
                    if existing.extra_metadata.get("submission") != submission:
                        raise ApiError(
                            409,
                            ErrorCode.AGENT_LAB_REQUEST_KEY_CONFLICT,
                            "This Lab request ID belongs to a different accepted prompt.",
                        )
                    return AgentLabMessage(
                        id=message_id,
                        tool_behavior=stored_tool_behavior(cast(dict[str, Any], existing.extra_metadata)),
                        request_id=request_id,
                        prompt=present(existing.content, "a stored Lab prompt part has content"),
                        created_at=_iso(existing.started_at),
                        attachments=existing.extra_metadata.get("attachments", []),
                        responses=[
                            AgentLabMessageResponse(**r.model_dump(), status="queued")
                            for r in agent_lab_sessions.stored_message_responses(existing)
                        ],
                    )
                candidates = {c.id: c for c in agent_lab_sessions.stored_candidates(conversation)}
                fingerprints = await agent_lab_sessions.dispatched_source_fingerprints(
                    conversation,
                    (candidates[r.candidate_id].agent_id for r in stored_responses if not r.observed),
                    session=session,
                )
                stored_responses = [
                    r
                    if r.observed
                    else r.model_copy(
                        update={"source_config_fingerprint": fingerprints[candidates[r.candidate_id].agent_id]}
                    )
                    for r in stored_responses
                ]
            message = await _persist_agent_lab_message(
                session_id=conversation.id,
                message_id=message_id,
                prompt=prompt,
                stored_responses=stored_responses,
                attachments=attachments,
                session=session,
                submission=submission,
                tool_behavior=tool_behavior,
            )
            if principal is not None:
                for response in stored_responses:
                    if not response.observed:
                        await enqueue_lane_in_session(
                            session,
                            principal=principal,
                            session_id=conversation.id,
                            summary_id=message_id,
                            candidate_id=response.candidate_id,
                            conversation_id=candidates[response.candidate_id].conversation_id,
                            message_id=response.message_id,
                            request_claims=request_claims,
                            dispatch_fingerprint=stored_dispatch_fingerprint(
                                candidates[response.candidate_id],
                                response,
                                prompt=prompt,
                                attachment_ids=[a.file_id for a in attachments],
                                tool_behavior=tool_behavior,
                            ),
                        )
                message = message.model_copy(
                    update={
                        "responses": [
                            r.model_copy(update={"status": "completed" if r.observed else "queued"})
                            for r in message.responses
                        ]
                    }
                )
    except AgentLabCandidateConflict as exc:
        raise ApiError(409, ErrorCode.AGENT_LAB_CANDIDATE_CONFLICT, str(exc)) from exc
    await notify_conversation_stream_changed(conversation.id)
    return message


class AgentLabMockTool(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool_id: str
    tool_name: str
    contract_hash: str
    output_schema: dict[str, Any] | None
    side_effects: Literal["none", "unclassified", "idempotent", "once"]
    mcp_envelope: bool


class AgentLabMockToolCatalog(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tools: list[AgentLabMockTool]
    next_offset: None = Field(default=None, description="Deprecated; always null. Continue with next_cursor.")
    next_cursor: str | None = Field(default=None, description="Continue the listing; null on the last page.")


async def _mock_tool_catalog_page(
    request: Request, current_user: AuthenticatedPrincipal, *, limit: int, cursor: str | None
) -> tuple[list[AgentLabMockTool], str | None]:
    """One (name, id) keyset page of the mockable tools, paged in SQL."""
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required to configure Lab mocks."
    )
    context = conversation_cursor_context(
        request, current_user, scope="agent-lab-mock-tools", filters=ConversationPageFilters(), visibility=None
    )
    try:
        after = decode_named_cursor(cursor, context=context) if cursor is not None else None
    except ValueError as exc:
        raise ApiError(400, ErrorCode.INVALID_LISTING_CURSOR, str(exc)) from exc
    tools, has_more = await available_mock_tool_page(after=after, limit=limit)
    next_cursor = encode_named_cursor(tools[-1].name, str(tools[-1].id), context=context) if has_more else None
    return [_agent_lab_mock_tool(tool) for tool in tools], next_cursor


@router.get("/tool-mock-catalog", response_model=AgentLabMockToolCatalog)
async def get_agent_lab_mock_tool_catalog(
    request: Request,
    limit: int = Query(100, ge=1, le=250),
    offset: int = Query(0, ge=0, le=0, description="Deprecated; use cursor-based pagination."),
    cursor: Annotated[str | None, Query(min_length=1, max_length=4096)] = None,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabMockToolCatalog:
    tools, next_cursor = await _mock_tool_catalog_page(request, current_user, limit=limit, cursor=cursor)
    return AgentLabMockToolCatalog(tools=tools, next_cursor=next_cursor)


def _agent_lab_mock_tool(tool: Tool) -> AgentLabMockTool:
    return AgentLabMockTool(
        tool_id=str(tool.id),
        tool_name=tool.name,
        contract_hash=tool_contract_hash(tool),
        output_schema=tool_output_schema(tool),
        side_effects=tool.side_effects,
        mcp_envelope=getattr(tool, "mcp_config", None) is not None,
    )


class AgentLabMockToolPage(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[AgentLabMockTool]
    next_cursor: str | None


@router.get("/tool-mock-catalog/page", response_model=AgentLabMockToolPage)
async def page_agent_lab_mock_tool_catalog(
    request: Request,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    limit: Annotated[int, Query(ge=1, le=250)] = 100,
    cursor: Annotated[str | None, Query(min_length=1, max_length=4096)] = None,
) -> AgentLabMockToolPage:
    items, next_cursor = await _mock_tool_catalog_page(request, current_user, limit=limit, cursor=cursor)
    return AgentLabMockToolPage(items=items, next_cursor=next_cursor)


@router.get("/seed", response_model=AgentLabSeed)
async def get_agent_lab_seed(
    source_conversation_id: str = Query(...),
    source_assistant_part_id: str = Query(...),
    source_user_part_id: str = Query(...),
    source_agent_id: str = Query(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSeed:
    """Preview what a seeded session would replay. Only creating the session reads the source on record."""
    loaded = await load_agent_lab_seed(
        AgentLabSeedRequest(
            source_conversation_id=source_conversation_id,
            source_assistant_part_id=source_assistant_part_id,
            source_user_part_id=source_user_part_id,
            source_agent_id=source_agent_id,
        ),
        current_user,
    )
    return loaded.seed


def _recommendation_in_progress_error(attempt_id: str) -> ApiError:
    message = "Recommendations are already being generated"
    return ApiError(
        status.HTTP_409_CONFLICT, ErrorCode.AGENT_LAB_RECOMMENDATION_IN_PROGRESS, message, {"attempt_id": attempt_id}
    )


@router.post(
    "/sessions/{session_id}/recommendations",
    response_model=AgentLabSession,
    status_code=status.HTTP_202_ACCEPTED,
    responses=api_error_responses(409),
    dependencies=_BY_RESOURCE,
)
async def generate_agent_lab_recommendations(
    request: AgentLabRecommendationRequest,
    http_request: Request,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    conversation = await require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    available_agent_ids = await agent_lab_sessions.require_writable_agent_lab_session(conversation)
    tenant_id = current_user.tenant_name
    if not tenant_id:
        raise ApiError(400, ErrorCode.AGENT_LAB_TENANT_REQUIRED, "Tenant context is required")
    auto = agent_lab_auto_state(conversation)
    if auto.attempt is not None and auto.attempt.status in {"queued", "processing"}:
        if not auto.attempt.job_id or not await expire_agent_lab_recommendation_if_stale(auto.attempt.job_id):
            raise _recommendation_in_progress_error(auto.attempt.id)
        previous_auto = auto
        auto = auto.model_copy(
            update={
                "attempt": auto.attempt.model_copy(
                    update={
                        "status": "failed",
                        "error": "Recommendation generation timed out before completion",
                    }
                ),
                "proposals": [],
            }
        )
        conversation = await _update_agent_lab_auto(conversation, auto, expected_auto=previous_auto)
    execution_principal = await get_execution_principal(http_request, current_user)
    current_user = execution_principal
    funding = execution_principal.runtime_budget_context
    if funding is None:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_BUDGET_CONTEXT_REQUIRED,
            "Recommendation generation requires the caller's trusted budget context",
        )
    snapshot = await _build_agent_lab_recommendation_evidence(
        conversation=conversation,
        feedback=request.feedback,
        current_user=current_user,
    )
    evidence_content = snapshot.model_dump_json()
    attempt_id = f"labrec_{uuid.uuid4().hex}"
    evidence_part_id = f"labrec_evidence_{attempt_id}"
    job_id = recommendation_job_id(attempt_id)
    retry_of_attempt_id = auto.attempt.id if auto.attempt is not None and auto.attempt.status == "failed" else None
    queued_attempt = AgentLabRecommendationAttempt(
        id=attempt_id,
        job_id=job_id,
        status="queued",
        retry_of_attempt_id=retry_of_attempt_id,
        evidence_part_id=evidence_part_id,
        evidence_sha256=hashlib.sha256(evidence_content.encode()).hexdigest(),
        evidence_bytes=len(evidence_content.encode()),
        analyst_model_id=request.analyst_model_id,
    )
    queued_auto = auto.model_copy(
        update={"mode": "auto", "feedback": request.feedback, "attempt": queued_attempt, "proposals": []}
    )
    updated: ConversationData | None = None
    try:
        await SystemEventStore.add_system_event_part(
            conversation_id=session_id,
            content=evidence_content,
            part_id=evidence_part_id,
            extra_metadata={
                agent_lab_sessions.AGENT_LAB_EVENT_KEY: "recommendation_evidence",
                "attempt_id": attempt_id,
                "source_conversation_id": snapshot.source_conversation_id,
                "show_in_history": False,
                "show_in_timeline": False,
                "ui_hidden": True,
            },
        )
        try:
            updated = await _update_agent_lab_auto(conversation, queued_auto, expected_auto=auto)
        except HTTPException as exc:
            if exc.status_code == status.HTTP_409_CONFLICT:
                latest = await require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
                latest_attempt = agent_lab_auto_state(latest).attempt
                if latest_attempt is not None and latest_attempt.status in {"queued", "processing"}:
                    raise _recommendation_in_progress_error(latest_attempt.id) from exc
            raise
        await enqueue_agent_lab_recommendation(
            session_id=session_id,
            attempt_id=attempt_id,
            evidence_part_id=evidence_part_id,
            user_id=current_user.user_id,
            budget_context=funding,
            model_policy_overlay=capture_runtime_model_policy_overlay(current_user),
            analyst_model_id=request.analyst_model_id,
        )
    except Exception:
        if updated is not None:
            failed_auto = queued_auto.model_copy(
                update={
                    "attempt": queued_attempt.model_copy(
                        update={"status": "failed", "error": "Recommendation job could not be queued"}
                    )
                }
            )
            try:
                await _update_agent_lab_auto(updated, failed_auto, expected_auto=queued_auto)
            except Exception:  # noqa: BLE001 - preserve the queue failure while still removing evidence below.
                runtime_events.log_agent_lab_recommendation_failure_publish_failed(logger, session_id, exc_info=True)
        await remove_agent_lab_recommendation_evidence(session_id, evidence_part_id, job_id)
        raise
    return await _agent_lab_session_response(updated, available_agent_ids=available_agent_ids)


@router.get(
    "/sessions/{session_id}/recommendations",
    response_model=AgentLabAutoState,
)
async def get_agent_lab_recommendation_state(
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabAutoState:
    conversation = await require_agent_lab_session(session_id, current_user.user_id, access_level="viewer")
    return agent_lab_auto_state(conversation)


def _recommendation_by_id(auto: AgentLabAutoState, proposal_id: str) -> AgentLabStoredProposal:
    stored = next((item for item in auto.proposals if item.proposal.id == proposal_id), None)
    if stored is None:
        raise ApiError(404, ErrorCode.AGENT_LAB_RECOMMENDATION_NOT_FOUND, f"Recommendation '{proposal_id}' not found")
    return stored


async def _update_agent_lab_auto(
    conversation: ConversationData,
    auto: AgentLabAutoState,
    *,
    expected_auto: AgentLabAutoState | None = None,
) -> ConversationData:
    try:
        return await update_agent_lab_auto_state(
            conversation,
            auto,
            expected_auto=expected_auto,
        )
    except ValueError as exc:
        if expected_auto is not None:
            raise ApiError(
                409,
                ErrorCode.AGENT_LAB_RECOMMENDATION_REVISION_CONFLICT,
                "This recommendation changed; reload and try again",
            ) from exc
        raise


@router.patch(
    "/sessions/{session_id}/recommendations/proposals/{proposal_id}",
    response_model=AgentLabSession,
    dependencies=_BY_RESOURCE,
)
async def update_agent_lab_recommendation(
    request: AgentLabProposalUpdateRequest,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    proposal_id: str = Path(..., description="Agent Lab proposal ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    conversation = await require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    available_agent_ids = await agent_lab_sessions.require_writable_agent_lab_session(conversation)
    auto = agent_lab_auto_state(conversation)
    stored = _recommendation_by_id(auto, proposal_id)
    if stored.status in {"approved", "rejected"}:
        raise ApiError(
            409, ErrorCode.AGENT_LAB_RECOMMENDATION_NOT_EDITABLE, "This recommendation can no longer be edited"
        )
    if stored.revision != request.revision:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_RECOMMENDATION_REVISION_CONFLICT,
            "This recommendation changed; reload and try again",
        )
    if request.proposal.id != proposal_id:
        raise ApiError(422, ErrorCode.AGENT_LAB_RECOMMENDATION_ID_MISMATCH, "Proposal id does not match the route")
    next_proposals = [
        item.model_copy(update={"proposal": request.proposal, "status": "edited", "revision": item.revision + 1})
        if item.proposal.id == proposal_id
        else item
        for item in auto.proposals
    ]
    updated = await _update_agent_lab_auto(
        conversation,
        auto.model_copy(update={"proposals": next_proposals}),
        expected_auto=auto,
    )
    return await _agent_lab_session_response(updated, available_agent_ids=available_agent_ids)


@router.post(
    "/sessions/{session_id}/recommendations/proposals/{proposal_id}/reject",
    response_model=AgentLabSession,
    dependencies=_BY_RESOURCE,
)
async def reject_agent_lab_recommendation(
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    proposal_id: str = Path(..., description="Agent Lab proposal ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    conversation = await require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    available_agent_ids = await agent_lab_sessions.require_writable_agent_lab_session(conversation)
    auto = agent_lab_auto_state(conversation)
    stored = _recommendation_by_id(auto, proposal_id)
    if stored.status == "approved":
        raise ApiError(
            409, ErrorCode.AGENT_LAB_RECOMMENDATION_STATE_CONFLICT, "An approved recommendation cannot be rejected"
        )
    next_proposals = [
        item.model_copy(update={"status": "rejected"}) if item.proposal.id == proposal_id else item
        for item in auto.proposals
    ]
    updated = await _update_agent_lab_auto(
        conversation,
        auto.model_copy(update={"proposals": next_proposals}),
        expected_auto=auto,
    )
    return await _agent_lab_session_response(updated, available_agent_ids=available_agent_ids)


async def _require_recommendation_source_candidate(
    source_agent_id: str, principal: AuthenticatedPrincipal
) -> AgentLabCandidate:
    resolved_source_candidates = await _resolve_candidates([source_agent_id], principal)
    source_catalog_candidate = next(
        (candidate for candidate in resolved_source_candidates if candidate.agent_id == source_agent_id),
        None,
    )
    if source_catalog_candidate is None:
        raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, "The source agent is no longer available")
    return source_catalog_candidate


@router.post(
    "/sessions/{session_id}/recommendations/proposals/{proposal_id}/approve",
    response_model=AgentLabSession,
)
async def approve_agent_lab_recommendation(
    http_request: Request,
    request: AgentLabProposalApprovalRequest | None = Body(
        default=None, description="The reviewed revision; when sent, a changed proposal is refused."
    ),
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    proposal_id: str = Path(..., description="Agent Lab proposal ID"),
    current_user: AuthenticatedPrincipal = _CANDIDATE_EDITOR,
    background_tasks: BackgroundTasks = None,  # type: ignore[assignment]
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> AgentLabSession | JSONResponse:
    """Approve a recommended proposal: add it as a new candidate and run it on the seeded prompt.

    Requires the source agent's creator or an admin. When the body names the reviewed ``revision``, a proposal that
    changed since then is refused with 409.
    """
    current_user = await get_execution_principal(http_request, current_user)
    with request_lane_publication(background_tasks, current_user, credentials) as request_claims:
        conversation = await require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
        available_agent_ids = await agent_lab_sessions.require_writable_agent_lab_session(conversation)
        payload = agent_lab_sessions.agent_lab_payload(conversation)
        auto = agent_lab_auto_state(conversation)
        stored_proposal = _recommendation_by_id(auto, proposal_id)
        if stored_proposal.status == "approved":
            return request_owned_lab_response(
                await _agent_lab_session_response(conversation, available_agent_ids=available_agent_ids),
                tasks=background_tasks,
                claims=request_claims,
                principal=current_user,
            )
        _validate_proposal_for_approval(stored_proposal, request)
        candidates = agent_lab_sessions.stored_candidates(conversation)
        if len(candidates) >= _MAX_CANDIDATES:
            raise ApiError(
                409,
                ErrorCode.AGENT_LAB_CANDIDATE_LIMIT_EXCEEDED,
                f"Agent Lab supports at most {_MAX_CANDIDATES} candidates",
            )
        source_seed = require_recommendation_seed(payload)
        source_catalog_candidate = await _require_recommendation_source_candidate(
            source_seed.source_agent_id, current_user
        )
        await load_configurable_agent_config(source_seed.source_agent_id, current_user)
        next_candidate = _candidate_with_next_slot_id(source_catalog_candidate, candidates)
        if conversation.owner_user_id is None:
            raise ApiError(409, ErrorCode.AGENT_LAB_SESSION_OWNER_MISSING, "The Lab session has no owner")
        db = await get_database()
        effective_config, setup = await resolve_draft(
            stored_proposal.proposal.effective_config,
            db=db,
            agent_id=source_seed.source_agent_id,
            principal=current_user,
            tested_user_id=conversation.owner_user_id,
            runtime_defaults=payload.get("evaluation_source", {}).get("runtime_overrides"),
            base=EvaluationLabSource.model_validate(payload["evaluation_source"]).setup
            if "evaluation_source" in payload
            else None,
        )
        runtime_overrides = AgentRuntimeOverrides.model_validate(effective_config.runtime_values())
        next_candidate = next_candidate.model_copy(update={"runtime_overrides": runtime_overrides})
        approved_proposals = [
            item.model_copy(
                update={
                    "status": "approved",
                    "approved_candidate_id": next_candidate.id,
                    "proposal": _proposal_with_effective_config(item.proposal, effective_config),
                }
            )
            if item.proposal.id == proposal_id
            else item
            for item in auto.proposals
        ]
        approved_auto = auto.model_copy(update={"proposals": approved_proposals})
        message_parts = await _session_message_parts_for_mutation(session_id)
        if not message_parts:
            raise ApiError(
                409, ErrorCode.AGENT_LAB_SOURCE_RESPONSE_UNAVAILABLE, "The seeded Lab response is unavailable"
            )
        message_part = message_parts[0]
        existing_message_responses = agent_lab_sessions.stored_message_responses(message_part)
        candidate_origin_id = f"{AGENT_LAB_METADATA_KEY}:recommendation:{session_id}:{proposal_id}"
        candidate_conversation_id = f"conv_{uuid.uuid5(uuid.NAMESPACE_URL, candidate_origin_id).hex[:12]}"
        experiment_candidate = AgentLabExperimentCandidate(
            **_stored_candidate_payload(next_candidate),
            conversation_id=candidate_conversation_id,
        )
        fingerprints = await agent_lab_sessions.dispatched_source_fingerprints(
            conversation, [experiment_candidate.agent_id]
        )
        response = AgentLabStoredMessageResponse(
            candidate_id=experiment_candidate.id,
            message_id=f"{_stored_message_id(message_part)}_{len(existing_message_responses)}",
            runtime_overrides=runtime_overrides,
            effective_config=effective_config,
            source_config_fingerprint=fingerprints[experiment_candidate.agent_id],
            setup=setup,
        )
        next_candidates = [*candidates, experiment_candidate]
        next_message_responses = [*existing_message_responses, response]
        session_metadata = {
            **conversation.metadata,
            AGENT_LAB_METADATA_KEY: {
                **payload,
                AGENT_LAB_CANDIDATES_KEY: [_stored_candidate_payload(candidate) for candidate in next_candidates],
                "auto": approved_auto.model_dump(exclude_none=True),
            },
        }
        try:
            approval_result = await agent_lab_dispatch_jobs.commit_agent_lab_recommendation_approval(
                session_id=session_id,
                owner_user_id=conversation.owner_user_id,
                agent_id=next_candidate.agent_id,
                child_id=candidate_conversation_id,
                child_title=f"{conversation.title or _DEFAULT_AGENT_LAB_TITLE} - {next_candidate.display_name}",
                child_origin_id=candidate_origin_id,
                child_metadata={
                    AGENT_LAB_METADATA_KEY: {
                        AGENT_LAB_EXPERIMENT_ID_KEY: session_id,
                        AGENT_LAB_CANDIDATE_ID_KEY: next_candidate.id,
                    }
                },
                session_metadata=session_metadata,
                expected_agent_lab_metadata=payload,
                message_id=message_part.id,
                request_claims=request_claims,
                lane_dispatch=agent_lab_dispatch_jobs.lane_job_metadata(
                    principal=current_user,
                    session_id=session_id,
                    summary_id=message_part.id,
                    candidate_id=response.candidate_id,
                    conversation_id=candidate_conversation_id,
                    message_id=response.message_id,
                    dispatch_fingerprint=stored_dispatch_fingerprint(
                        experiment_candidate,
                        response,
                        prompt=message_part.content,
                        attachment_ids=agent_lab_sessions.stored_attachment_ids(message_part),
                        tool_behavior=stored_tool_behavior(cast(dict[str, Any], message_part.extra_metadata)),
                    ),
                ),
                message_responses=[_stored_message_response_payload(item) for item in next_message_responses],
            )
        except ValueError as exc:
            raise ApiError(409, ErrorCode.AGENT_LAB_RECOMMENDATION_APPROVAL_INVALID, str(exc)) from exc
        if approval_result is None:
            latest = await require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
            latest_auto = agent_lab_auto_state(latest)
            latest_proposal = _recommendation_by_id(latest_auto, proposal_id)
            if latest_proposal.status == "approved":
                return request_owned_lab_response(
                    await _agent_lab_session_response(latest, available_agent_ids=available_agent_ids),
                    tasks=background_tasks,
                    claims=request_claims,
                    principal=current_user,
                )
            raise ApiError(
                409, ErrorCode.AGENT_LAB_RECOMMENDATION_REVISION_CONFLICT, "The Agent Lab recommendation changed"
            )
        updated, _candidate_conversation = approval_result
        return request_owned_lab_response(
            await _agent_lab_session_response(updated, available_agent_ids=available_agent_ids),
            tasks=background_tasks,
            claims=request_claims,
            principal=current_user,
        )


def _validate_proposal_for_approval(
    stored_proposal: AgentLabStoredProposal, request: AgentLabProposalApprovalRequest | None
) -> None:
    if stored_proposal.status == "rejected":
        raise ApiError(
            409, ErrorCode.AGENT_LAB_RECOMMENDATION_STATE_CONFLICT, "A rejected recommendation cannot be approved"
        )
    if request is not None and stored_proposal.revision != request.revision:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_RECOMMENDATION_REVISION_CONFLICT,
            "This recommendation changed; reload and try again",
        )


@router.post(
    "/sessions/{session_id}/messages/{message_id}/responses/{candidate_id}/promote",
    response_model=AgentLabPromotedAgent,
    status_code=status.HTTP_201_CREATED,
)
async def promote_agent_lab_response(
    request: AgentLabPromotionRequest,
    http_request: Request,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    message_id: str = Path(..., description="Agent Lab message ID"),
    candidate_id: str = Path(..., description="Agent Lab candidate ID"),
    current_user: AuthenticatedPrincipal = _AGENT_CREATOR,
) -> AgentLabPromotedAgent:
    await bind_knowledge_base_scope_authority(http_request, current_user)
    current_user = await get_execution_principal(http_request, current_user)
    conversation = await require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    if request.destination == "fork":
        await agent_lab_sessions.require_writable_agent_lab_session(conversation)
    part = await ConversationService.get_conversation_part(message_id, conversation_id=session_id)
    if part is None or not isinstance(part.extra_metadata, dict):
        raise ApiError(404, ErrorCode.AGENT_LAB_MESSAGE_NOT_FOUND, "Agent Lab message not found")
    responses = agent_lab_sessions.stored_message_responses(part)
    response = next((item for item in responses if item.candidate_id == candidate_id), None)
    if response is None:
        raise ApiError(404, ErrorCode.AGENT_LAB_RESPONSE_NOT_FOUND, "Agent Lab response not found")
    if response.observed:
        raise ApiError(409, ErrorCode.AGENT_LAB_ORIGINAL_RESPONSE_READONLY, "The original response cannot be promoted")
    candidate = next(
        (item for item in agent_lab_sessions.stored_candidates(conversation) if item.id == candidate_id), None
    )
    if candidate is None:
        raise ApiError(404, ErrorCode.AGENT_LAB_CANDIDATE_NOT_FOUND, "Agent Lab candidate not found")
    source_request_sha = None
    if request.destination == "source":
        require_user_principal(current_user, detail="Source apply requires an explicit user review")
        await load_configurable_agent_config(candidate.agent_id, current_user)
        source_request_sha = canonical_json_hash(
            {
                "session_id": session_id,
                "message_id": message_id,
                "candidate_id": candidate_id,
                "request": request.model_dump(mode="json"),
            }
        )
        try:
            replay = await source_change_replay(
                candidate.agent_id, cast(uuid.UUID, request.request_id), source_request_sha, current_user
            )
        except SourceChangeConflict as exc:
            raise ApiError(409, ErrorCode.AGENT_LAB_SOURCE_CHANGE_CONFLICT, str(exc)) from exc
        if replay is not None:
            return await source_change_result(replay, current_user)
    try:
        if request.destination == "source":
            await agent_lab_sessions.require_writable_agent_lab_session(conversation)
        return await _promote_selected_response(
            request=request,
            conversation=conversation,
            candidate=candidate,
            response=response,
            current_user=current_user,
            source_request_sha=source_request_sha,
        )
    except HTTPException as failure:
        # A concurrent identical apply can commit after the first receipt read,
        # making its newly saved prompt fail this request's preflight validation.
        if request.destination == "source" and failure.status_code in (409, 422):
            try:
                replay = await source_change_replay(
                    candidate.agent_id, cast(uuid.UUID, request.request_id), cast(str, source_request_sha), current_user
                )
            except SourceChangeConflict as exc:
                raise ApiError(409, ErrorCode.AGENT_LAB_SOURCE_CHANGE_CONFLICT, str(exc)) from exc
            if replay is not None:
                return await source_change_result(replay, current_user)
        raise


async def _promote_selected_response(
    *,
    request: AgentLabPromotionRequest,
    conversation: ConversationData,
    candidate: AgentLabExperimentCandidate,
    response: AgentLabStoredMessageResponse,
    current_user: AuthenticatedPrincipal,
    source_request_sha: str | None,
) -> AgentLabPromotedAgent:
    session_id, candidate_id = conversation.id, candidate.id
    payload = agent_lab_sessions.agent_lab_payload(conversation)
    owner_user_id = present(conversation.owner_user_id, "an Agent Lab session belongs to its creator")
    if "evaluation_source" not in payload:
        if request.evaluation_run_id is not None:
            raise ApiError(
                409,
                ErrorCode.AGENT_LAB_EVALUATION_REQUIRED,
                "This Lab session has no evaluation configuration to select",
            )
        runs = await ConversationService.list_runs(
            candidate.conversation_id, message_ids=(response.message_id,), limit=1
        )
        if not runs or runs[0].status != "completed":
            raise ApiError(
                409, ErrorCode.AGENT_LAB_RESPONSE_NOT_COMPLETED, "Only a completed candidate response can be promoted"
            )
        if response.source_config_fingerprint is None:
            raise ApiError(
                409,
                ErrorCode.AGENT_LAB_PROMOTION_CONFIG_CONFLICT,
                "This response has no recorded agent configuration; retry it before promoting",
            )
        return await create_improved_agent(
            source_agent_id=candidate.agent_id,
            name=request.name,
            description=request.description,
            current_user=current_user,
            tested_user_id=owner_user_id,
            effective_config=response.effective_config,
            runtime_overrides=response.runtime_overrides.model_dump(exclude_none=True)
            if response.runtime_overrides
            else {},
            tested_runtime=None,
            source_config_fingerprint=response.source_config_fingerprint,
            runtime_defaults=None,
            creation_metadata={"agent_lab_origin": {"session_id": session_id, "candidate_id": candidate_id}},
            setup=await _promotable_response_setup(
                response.setup, response.effective_config, candidate.agent_id, current_user, request.destination
            ),
        )
    source = EvaluationLabSource.model_validate(payload["evaluation_source"])
    # agent_lab_evaluations imports this module at load for its route models.

    winner = await require_evaluated_lab_winner(
        conversation,
        candidate_id,
        response,
        evaluation_run_id=request.evaluation_run_id,
        candidate_position=request.candidate_position,
    )
    try:
        saved_run = ProductRunReceipt.model_validate(winner.run, from_attributes=True)
        promotion_evidence = AgentLabPromotionEvidence(
            trials_per_question=winner.trials_per_question,
            session_id=session_id,
            candidate_id=candidate_id,
            message_id=response.message_id,
            source_agent_id=candidate.agent_id,
            baseline=product_scoring_receipt(saved_run, candidate_position=winner.baseline_position),
            validated=product_scoring_receipt(saved_run, candidate_position=winner.candidate_position),
        )
    except ValueError as exc:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_VALIDATION_INCOMPLETE,
            "The validation scoring evidence is incomplete; run a new validation",
        ) from exc
    source_apply = None
    if request.destination == "source":
        source_apply = AgentLabSourceApplyIntent(
            request_id=cast(uuid.UUID, request.request_id),
            expected_revision=cast(int, request.expected_source_revision),
            request_sha256=cast(str, source_request_sha),
            role="agent" if candidate.kind == "agent" else "sub_agent",
            evidence=promotion_evidence,
        )
    return await create_improved_agent(
        source_agent_id=candidate.agent_id,
        name=request.name,
        description=request.description,
        source_apply=source_apply,
        promotion_evidence=None if source_apply is not None else promotion_evidence,
        current_user=current_user,
        tested_user_id=owner_user_id,
        effective_config=candidate_resource_overrides(winner.overrides),
        runtime_overrides={},
        tested_runtime={**request_settings(winner.overrides), **winner.runtime.model_dump(exclude_none=True)},
        source_config_fingerprint=present(
            source.source_config_fingerprint, "the evaluated winner's source matched its fingerprint"
        ),
        runtime_defaults=source.runtime_overrides,
        creation_metadata={},
        setup=await _promotable_response_setup(
            recorded_setup(winner.overrides),
            candidate_resource_overrides(winner.overrides),
            candidate.agent_id,
            current_user,
            request.destination,
        ),
    )


async def _promotable_response_setup(
    setup: RecordedSetup | None,
    effective_config: CandidateConfigOverrides | None,
    agent_id: str,
    principal: AuthenticatedPrincipal,
    destination: Literal["fork", "source"],
) -> ResolvedSetup | None:
    """The setup a promoted Lab response saves; see ``require_promotable_setup``."""
    return await require_promotable_setup(
        setup,
        effective_config,
        agent_id=agent_id,
        principal=principal,
        location="the candidate's setup",
        saved_on="clone" if destination == "fork" else "source",
    )


@router.get("/candidates", response_model=AgentLabCandidateListResponse)
async def list_agent_lab_candidates(
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabCandidateListResponse:
    return AgentLabCandidateListResponse(candidates=await _agent_lab_candidates(current_user))


@router.get("/sessions", response_model=AgentLabSessionListResponse)
async def list_agent_lab_sessions(
    request: Request,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0, deprecated=True, description=DEPRECATED_OFFSET),
    cursor: Annotated[str | None, Query(min_length=1, max_length=4096)] = None,
) -> AgentLabSessionListResponse:
    skip = legacy_offset(offset, cursor)
    page = await _agent_lab_session_page(request, current_user, limit=limit, cursor=cursor, legacy_offset=skip)
    return AgentLabSessionListResponse(
        sessions=page.items, total=page.total, limit=limit, offset=skip, next_cursor=page.next_cursor
    )


async def _agent_lab_session_list_items(sessions: Sequence[ConversationData]) -> list[AgentLabSession]:
    first_prompts = await ConversationService.get_first_conversation_part_contents(
        [conversation.id for conversation in sessions],
        part_type="system_event",
        extra_metadata_contains={agent_lab_sessions.AGENT_LAB_EVENT_KEY: agent_lab_sessions.AGENT_LAB_MESSAGE_EVENT},
        content_limit=_TITLE_MAX_CHARS,
    )
    candidate_agent_ids = {
        candidate.agent_id
        for conversation in sessions
        for candidate in agent_lab_sessions.stored_candidates(conversation)
    }
    db = await get_database()
    assignments_by_agent_id = await get_active_agent_tool_counts(db, candidate_agent_ids)
    available_agent_ids = await agent_lab_sessions.available_agent_lab_agent_ids()
    response_sessions = []
    for conversation in sessions:
        response_sessions.append(
            _conversation_to_session(
                conversation,
                assignments_by_agent_id,
                available_agent_ids=available_agent_ids,
            ).model_copy(
                update={
                    "title": _agent_lab_list_title(
                        conversation,
                        first_prompts.get(conversation.id),
                    ),
                }
            )
        )
    return response_sessions


@router.get("/sessions/page", response_model=AgentLabSessionPageResponse)
async def page_agent_lab_sessions(
    request: Request,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    cursor: Annotated[str | None, Query(min_length=1, max_length=4096)] = None,
) -> AgentLabSessionPageResponse:
    """Live recent-activity continuation; refresh page one to discover newly active sessions."""
    return await _agent_lab_session_page(request, current_user, limit=limit, cursor=cursor, legacy_offset=0)


async def _agent_lab_session_page(
    request: Request, current_user: AuthenticatedPrincipal, *, limit: int, cursor: str | None, legacy_offset: int
) -> AgentLabSessionPageResponse:
    metadata = {AGENT_LAB_METADATA_KEY: {AGENT_LAB_CANDIDATES_KEY: []}}
    filters = ConversationPageFilters(
        user_id=current_user.user_id,
        viewer_user_id=current_user.user_id,
        origin_type=AGENT_LAB_ORIGIN_TYPE,
        metadata_contains=metadata,
    )
    context = conversation_cursor_context(
        request, current_user, scope="agent-lab-sessions", filters=filters, visibility=None
    )
    after = decode_conversation_cursor(cursor, context=context) if cursor is not None else None
    page, total = await asyncio.gather(
        ConversationService.list_conversation_page(
            filters=filters, limit=limit, after=after, legacy_offset=legacy_offset
        ),
        ConversationService.count_conversations(
            user_id=current_user.user_id,
            origin_type=AGENT_LAB_ORIGIN_TYPE,
            metadata_contains=metadata,
            viewer_user_id=current_user.user_id,
        ),
    )
    next_cursor = None
    if page.has_more:
        anchor = page.conversations[-1]
        next_cursor = encode_conversation_cursor(
            ConversationPagePosition(anchor.updated_at, anchor.id), context=context
        )
    return AgentLabSessionPageResponse(
        items=await _agent_lab_session_list_items(page.conversations), next_cursor=next_cursor, total=total
    )


@router.post("/sessions", response_model=AgentLabSession, status_code=status.HTTP_201_CREATED, dependencies=_BY_CALLER)
async def create_agent_lab_session(
    request: AgentLabCreateSessionRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    return await start_agent_lab_session(request, current_user)


async def start_agent_lab_session(
    request: AgentLabCreateSessionRequest,
    current_user: AuthenticatedPrincipal,
    *,
    evaluation_source: EvaluationLabSource | None = None,
) -> AgentLabSession:
    candidates = await _resolve_candidates(request.candidate_ids, current_user)
    loaded_seed = (
        await load_agent_lab_seed(request.seed, current_user, evaluation_source=evaluation_source)
        if request.seed is not None
        else None
    )
    seed = loaded_seed.seed if loaded_seed is not None else None
    if seed is not None and seed.source_agent_id not in {candidate.agent_id for candidate in candidates}:
        raise ApiError(
            422,
            ErrorCode.AGENT_LAB_SOURCE_CANDIDATE_REQUIRED,
            "The source agent must remain selected for a seeded experiment",
        )
    if evaluation_source is not None:
        if seed is None:
            raise ValueError("Evaluation provenance requires a seeded experiment")
        candidates = [
            candidate.model_copy(update={"runtime_overrides": seed.source_runtime_defaults, "setup": source_setup})
            for candidate in candidates
            for source_setup in [evaluation_source.setup if candidate.agent_id == seed.source_agent_id else None]
        ]
    behavior = request.tool_behavior
    if behavior is None and seed is not None:
        behavior = ToolBehavior.model_validate(
            {"mode": "isolated", "tool_mocks": evaluation_source.tool_mocks if evaluation_source else []}
        )
    if behavior is not None:
        try:
            await validate_saved_tool_mocks(behavior.tool_mocks)
        except ValueError as exc:
            raise ApiError(422, ErrorCode.AGENT_LAB_SESSION_INVALID, str(exc)) from exc
    # A chat seed's own question always replays the observed turn's tool results; the requested or default
    # session policy governs only later prompts.
    seed_behavior = (
        ToolBehavior(mode="recorded", recorded_tool_calls=seed.recorded_tool_calls)
        if seed is not None and evaluation_source is None
        else behavior
    )
    title = request.title or _DEFAULT_CONVERSATION_TITLE
    title_mode = _TITLE_MODE_MANUAL if request.title is not None else _TITLE_MODE_AUTO
    source_conversation_id = seed.source_conversation_id if seed is not None else None
    source_seed = (
        AgentLabSeedAudit(
            source_conversation_id=seed.source_conversation_id,
            source_assistant_part_id=seed.source_assistant_part_id,
            source_user_part_id=seed.source_user_part_id,
            source_agent_id=seed.source_agent_id,
            source_runtime_defaults=seed.source_runtime_defaults,
            history_turn_count=len(seed.history),
        )
        if seed is not None
        else None
    )
    source_errors = (
        await source_turn_tool_errors(
            seed.source_conversation_id, seed.source_user_part_id, seed.source_assistant_part_id
        )
        if seed is not None
        else None
    )
    candidate_title = request.title or _DEFAULT_AGENT_LAB_TITLE
    main_agent = next((candidate for candidate in candidates if candidate.kind == "agent"), None) or candidates[0]
    db = await get_database()
    async with write_scope(db, None) as sql_session:  # Boundary: notification follows commit.
        session = await ConversationService.create_conversation(
            owner_user_id=current_user.user_id,
            title=title,
            automatic_title=title_mode == _TITLE_MODE_AUTO,
            agent_id=main_agent.agent_id,
            origin_type=AGENT_LAB_ORIGIN_TYPE,
            metadata=_agent_lab_metadata(
                candidates=[],
                title_mode=title_mode,
                source_conversation_id=source_conversation_id,
                source_seed=source_seed,
                evaluation_source=evaluation_source,
                source_execution_issues=source_errors,
                tool_behavior=behavior,
            ),
            session=sql_session,
        )
        experiment_candidates = []
        for candidate in candidates:
            resolved, child = await _create_agent_lab_candidate_conversation(
                user_id=current_user.user_id,
                title=candidate_title,
                experiment_id=session.id,
                candidate=candidate,
                session=sql_session,
            )
            if loaded_seed is not None:
                await write_seed_history(sql_session, child.id, loaded_seed.history_parts)
            experiment_candidates.append(
                AgentLabExperimentCandidate(
                    **_stored_candidate_payload(resolved),
                    conversation_id=child.id,
                )
            )
        row = await replace_conversation_metadata(
            sql_session,
            session.id,
            {
                **session.metadata,
                **_agent_lab_metadata(
                    candidates=experiment_candidates,
                    title_mode=title_mode,
                    source_conversation_id=source_conversation_id,
                    source_seed=source_seed,
                    evaluation_source=evaluation_source,
                    source_execution_issues=source_errors,
                    tool_behavior=behavior,
                ),
            },
        )
        updated = row_mapping.conversation_to_data(row)
        seeded_message = None
        if loaded_seed is not None:
            seed = loaded_seed.seed
            seeded_message = await _create_seeded_agent_lab_message(
                session_id=updated.id,
                candidates=experiment_candidates,
                seed=seed,
                session=sql_session,
                tool_behavior=seed_behavior,
            )
            await record_seed_read(current_user, loaded_seed, updated.id, sql_session)
    if seeded_message is not None:
        await notify_conversation_stream_changed(updated.id)
    logger.info(
        f"Created Agent Lab session: {updated.id}",
        event="agent_lab_session_created",
        data={
            "session_id": updated.id,
            "user_id": current_user.user_id,
            "candidate_ids": [candidate.id for candidate in candidates],
            "candidate_count": len(experiment_candidates),
        },
    )
    db = await get_database()
    assignments_by_agent_id = await get_active_agent_tool_counts(
        db,
        [candidate.agent_id for candidate in candidates],
    )
    available_agent_ids = await agent_lab_sessions.available_agent_lab_agent_ids()
    return _conversation_to_session(
        updated,
        assignments_by_agent_id,
        messages=[seeded_message] if seed is not None and seeded_message is not None else None,
        available_agent_ids=available_agent_ids,
    )


@router.post("/sessions/{session_id}/candidates", response_model=AgentLabSession)
async def add_agent_lab_candidate(
    request: AgentLabCandidateMutationRequest,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    current_user: AuthenticatedPrincipal = _CANDIDATE_EDITOR,
) -> AgentLabSession:
    conversation, payload, message_parts, available_agent_ids = await _require_configurable_agent_lab_session(
        session_id,
        current_user.user_id,
    )
    candidates = agent_lab_sessions.stored_candidates(conversation)
    if len(candidates) >= _MAX_CANDIDATES:
        raise ApiError(
            422,
            ErrorCode.AGENT_LAB_CANDIDATE_LIMIT_EXCEEDED,
            f"Agent Lab sessions cannot contain more than {_MAX_CANDIDATES} candidates",
        )

    candidate = _candidate_with_next_slot_id(
        (await _resolve_candidates([request.candidate_id], current_user))[0], candidates
    )
    await load_configurable_agent_config(candidate.agent_id, current_user)
    stored_responses = None
    if isinstance(payload.get("source_seed"), dict) and message_parts:
        stored_responses = agent_lab_sessions.stored_message_responses(message_parts[0])
        stored_responses.append(
            AgentLabStoredMessageResponse(
                candidate_id=candidate.id,
                message_id=f"{_stored_message_id(message_parts[0])}_{len(stored_responses)}",
            )
        )
    updated = await _commit_agent_lab_candidate_change(
        conversation,
        metadata=_candidate_change_metadata(conversation, candidates),
        message_parts=message_parts,
        responses=None
        if stored_responses is None
        else [_stored_message_response_payload(item) for item in stored_responses],
        new_candidate=_stored_candidate_payload(candidate),
        seed_history_conversation_id=candidates[0].conversation_id if stored_responses is not None else None,
    )

    logger.info(
        f"Added Agent Lab candidate: {session_id}/{candidate.id}",
        event="agent_lab_candidate_added",
        data={"session_id": session_id, "candidate_id": candidate.id, "user_id": current_user.user_id},
    )
    return await _agent_lab_session_response(updated, available_agent_ids=available_agent_ids)


@router.patch("/sessions/{session_id}/candidates/{candidate_id}", response_model=AgentLabSession)
async def replace_agent_lab_candidate(
    request: AgentLabCandidateMutationRequest,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    candidate_id: str = Path(..., description="Agent Lab candidate slot ID"),
    current_user: AuthenticatedPrincipal = _CANDIDATE_EDITOR,
) -> AgentLabSession:
    conversation, payload, message_parts, available_agent_ids = await _require_configurable_agent_lab_session(
        session_id,
        current_user.user_id,
    )
    candidates = agent_lab_sessions.stored_candidates(conversation)
    candidate_index = next((index for index, candidate in enumerate(candidates) if candidate.id == candidate_id), None)
    if candidate_index is None:
        raise ApiError(
            404,
            ErrorCode.AGENT_LAB_CANDIDATE_NOT_FOUND,
            f"Agent Lab candidate '{candidate_id}' not found in session '{session_id}'",
        )
    if _seed_candidate_id(payload, candidates) == candidate_id:
        raise ApiError(
            409, ErrorCode.AGENT_LAB_ORIGINAL_RESPONSE_READONLY, "The original Agent Lab response is read-only"
        )

    current_candidate = candidates[candidate_index]
    requested_candidate = (await _resolve_candidates([request.candidate_id], current_user))[0]
    await load_configurable_agent_config(requested_candidate.agent_id, current_user)
    next_candidate = AgentLabExperimentCandidate(
        **_stored_candidate_payload(requested_candidate),
        conversation_id=current_candidate.conversation_id,
    ).model_copy(
        update={
            "id": current_candidate.id,
            "runtime_overrides": (
                current_candidate.runtime_overrides
                if current_candidate.agent_id == requested_candidate.agent_id
                else None
            ),
        }
    )

    next_candidates = [*candidates]
    next_candidates[candidate_index] = next_candidate
    stored_responses = None
    if message_parts:
        stored_responses = [
            stored_response.model_copy(update={"runtime_overrides": next_candidate.runtime_overrides})
            if stored_response.candidate_id == candidate_id
            else stored_response
            for stored_response in agent_lab_sessions.stored_message_responses(message_parts[0])
        ]
    updated = await _commit_agent_lab_candidate_change(
        conversation,
        metadata=_candidate_change_metadata(conversation, next_candidates),
        message_parts=message_parts,
        responses=None
        if stored_responses is None
        else [_stored_message_response_payload(item) for item in stored_responses],
        replacement=_stored_candidate_payload(next_candidate),
    )

    logger.info(
        f"Replaced Agent Lab candidate: {session_id}/{candidate_id}",
        event="agent_lab_candidate_replaced",
        data={
            "session_id": session_id,
            "candidate_id": candidate_id,
            "agent_id": next_candidate.agent_id,
            "user_id": current_user.user_id,
        },
    )
    return await _agent_lab_session_response(updated, available_agent_ids=available_agent_ids)


@router.delete("/sessions/{session_id}/candidates/{candidate_id}", response_model=AgentLabSession)
async def remove_agent_lab_candidate(
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    candidate_id: str = Path(..., description="Agent Lab candidate slot ID"),
    current_user: AuthenticatedPrincipal = _CANDIDATE_EDITOR,
) -> AgentLabSession:
    conversation, payload, message_parts, available_agent_ids = await _require_configurable_agent_lab_session(
        session_id,
        current_user.user_id,
    )
    candidates = agent_lab_sessions.stored_candidates(conversation)
    if len(candidates) <= _MIN_CANDIDATES:
        raise ApiError(
            422,
            ErrorCode.AGENT_LAB_CANDIDATE_REQUIRED,
            f"Agent Lab sessions must contain at least {_MIN_CANDIDATES} candidate",
        )
    candidate_index = next((index for index, candidate in enumerate(candidates) if candidate.id == candidate_id), None)
    if candidate_index is None:
        raise ApiError(
            404,
            ErrorCode.AGENT_LAB_CANDIDATE_NOT_FOUND,
            f"Agent Lab candidate '{candidate_id}' not found in session '{session_id}'",
        )
    if _seed_candidate_id(payload, candidates) == candidate_id:
        raise ApiError(
            409, ErrorCode.AGENT_LAB_ORIGINAL_RESPONSE_READONLY, "The original Agent Lab response is read-only"
        )
    current_candidate = candidates[candidate_index]
    next_candidates = [candidate for candidate in candidates if candidate.id != candidate_id]
    stored_responses = None
    if message_parts:
        stored_responses = [
            response
            for response in agent_lab_sessions.stored_message_responses(message_parts[0])
            if response.candidate_id != candidate_id
        ]
    updated = await _commit_agent_lab_candidate_change(
        conversation,
        metadata=_candidate_change_metadata(conversation, next_candidates),
        message_parts=message_parts,
        responses=None
        if stored_responses is None
        else [_stored_message_response_payload(item) for item in stored_responses],
        removed=_stored_candidate_payload(current_candidate),
    )

    logger.info(
        f"Removed Agent Lab candidate: {session_id}/{candidate_id}",
        event="agent_lab_candidate_removed",
        data={"session_id": session_id, "candidate_id": candidate_id, "user_id": current_user.user_id},
    )
    return await _agent_lab_session_response(updated, available_agent_ids=available_agent_ids)


@router.delete("/sessions/{session_id}", status_code=status.HTTP_204_NO_CONTENT, dependencies=_BY_RESOURCE)
async def delete_agent_lab_session(
    session_id: Annotated[str, Path(description="Agent Lab session conversation ID")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
) -> None:
    # Configuration drift prevents execution, but must not prevent owner erasure.
    await require_agent_lab_session(session_id, current_user.user_id, access_level="owner")
    if not await ConversationService.delete_conversation(session_id):
        raise ApiError(404, ErrorCode.AGENT_LAB_SESSION_NOT_FOUND, "Agent Lab session not found")


async def _agent_lab_session_response(
    conversation: ConversationData, *, available_agent_ids: set[str]
) -> AgentLabSession:
    candidates = agent_lab_sessions.stored_candidates(conversation)
    db = await get_database()
    assignments_by_agent_id = await get_active_agent_tool_counts(
        db,
        [candidate.agent_id for candidate in candidates],
    )
    messages, messages_before_seq = await _session_messages(conversation.id, candidates)
    result = _conversation_to_session(
        conversation,
        assignments_by_agent_id,
        messages,
        messages_before_seq=messages_before_seq,
        available_agent_ids=available_agent_ids,
    )
    if result.evaluation_source is not None:
        result.evaluation_runs = await EvaluationRunService.list_lab_evaluations(session_id=conversation.id)
        if result.source_seed is not None and "source_execution_issues" not in agent_lab_sessions.agent_lab_payload(
            conversation
        ):
            seed = result.source_seed
            result.execution_issues.extend(
                await source_turn_tool_errors(
                    seed.source_conversation_id, seed.source_user_part_id, seed.source_assistant_part_id
                )
            )
        result.created_agents = await _created_agents_for_session(conversation.id)

        result.source_changes = await source_changes_for_session(conversation.id)
    return result


@router.get("/sessions/{session_id}", response_model=AgentLabSession)
async def get_agent_lab_session(
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabSession:
    conversation = await require_agent_lab_session(session_id, current_user.user_id)
    return await _agent_lab_session_response(
        conversation, available_agent_ids=await agent_lab_sessions.available_agent_lab_agent_ids()
    )


@router.patch(
    "/sessions/{session_id}/candidates/{candidate_id}/overrides",
    response_model=AgentLabSession,
)
async def update_agent_lab_candidate_overrides(
    request: AgentLabUpdateCandidateOverridesRequest,
    http_request: Request,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    candidate_id: str = Path(..., description="Agent Lab candidate ID"),
    current_user: AuthenticatedPrincipal = _CANDIDATE_EDITOR,
) -> AgentLabSession:
    current_user = await get_execution_principal(http_request, current_user)
    conversation = await require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    available_agent_ids = await agent_lab_sessions.require_writable_agent_lab_session(conversation)
    payload = agent_lab_sessions.agent_lab_payload(conversation)
    updated_candidates: list[AgentLabStoredCandidate] = []
    matched_candidate = False
    for candidate in agent_lab_sessions.stored_candidates(conversation, payload=payload):
        if candidate.id == candidate_id:
            await load_configurable_agent_config(candidate.agent_id, current_user)
            runtime_overrides = request.runtime_overrides
            if runtime_overrides is not None:
                llm_override_values = {
                    key: value
                    for key, value in runtime_overrides.model_dump(exclude_none=True).items()
                    if key in LLM_CONFIG_KEYS
                }
                if llm_override_values:
                    await resolve_candidate_overrides(
                        CandidateConfigOverrides.model_validate({"runtime_overrides": llm_override_values}),
                        db=await get_database(),
                        agent_id=candidate.agent_id,
                        tenant_id=current_user.tenant_name,
                        principal=current_user,
                        allow_model_fallback=runtime_overrides.model is None,
                    )
            candidate = candidate.model_copy(update={"runtime_overrides": request.runtime_overrides})
            matched_candidate = True
        updated_candidates.append(candidate)
    if not matched_candidate:
        raise ApiError(
            404,
            ErrorCode.AGENT_LAB_CANDIDATE_NOT_FOUND,
            f"Agent Lab candidate '{candidate_id}' not found in session '{session_id}'",
        )

    updated = await _commit_agent_lab_candidate_change(
        conversation,
        metadata={
            AGENT_LAB_METADATA_KEY: {
                **payload,
                "candidates": [_stored_candidate_payload(candidate) for candidate in updated_candidates],
            },
        },
    )
    return await _agent_lab_session_response(updated, available_agent_ids=available_agent_ids)


@router.get("/sessions/{session_id}/messages", response_model=AgentLabMessagePage)
async def list_agent_lab_messages(
    session_id: str,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    before_seq: Annotated[int, Query(ge=1)],
) -> AgentLabMessagePage:
    conversation = await require_agent_lab_session(session_id, current_user.user_id)
    candidates = agent_lab_sessions.stored_candidates(conversation)
    messages, cursor = await _session_messages(session_id, candidates, before_seq=before_seq)
    return AgentLabMessagePage(messages=messages, next_before_seq=cursor)


@router.post("/sessions/{session_id}/messages", response_model=AgentLabCreateMessageResponse, dependencies=_BY_RESOURCE)
async def create_agent_lab_message(
    request: AgentLabCreateMessageRequest,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    http_request: Request = None,  # type: ignore[assignment]
    background_tasks: BackgroundTasks = None,  # type: ignore[assignment]
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> AgentLabCreateMessageResponse | JSONResponse:
    current_user = await get_execution_principal(http_request, current_user)
    with request_lane_publication(background_tasks, current_user, credentials) as request_claims:
        conversation = await require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
        await agent_lab_sessions.require_writable_agent_lab_session(conversation)
        candidates = agent_lab_sessions.stored_candidates(conversation)

        attachment_metadata = await gather_authorized_attachment_metadata_by_file_id(
            request.attachment_ids, current_user
        )
        attachments = [_attachment_file_metadata_response(item) for item in attachment_metadata.values()]
        message_id = (
            f"labmsg_{uuid.uuid5(uuid.NAMESPACE_URL, f'{session_id}:{current_user.user_id}:{request.request_id}').hex}"
            if request.request_id is not None
            else f"labmsg_{uuid.uuid4().hex}"
        )
        stored_response_messages = [
            AgentLabStoredMessageResponse(
                candidate_id=candidate.id,
                message_id=f"{message_id}_{index}",
                runtime_overrides=(
                    candidate.runtime_overrides
                    if candidate.runtime_overrides is not None
                    else RecordedAgentRuntimeOverrides()
                ),
                setup=candidate.setup,
            )
            for index, candidate in enumerate(candidates)
        ]
        behavior = (
            request.tool_behavior
            if request.tool_behavior is not None
            else stored_tool_behavior(agent_lab_sessions.agent_lab_payload(conversation))
        )
        if behavior is not None:
            try:
                await validate_saved_tool_mocks(behavior.tool_mocks)
            except ValueError as exc:
                raise ApiError(422, ErrorCode.AGENT_LAB_MESSAGE_INVALID, str(exc)) from exc
        message = await _persist_current_agent_lab_message(
            conversation,
            message_id=message_id,
            prompt=request.message,
            stored_responses=stored_response_messages,
            attachments=attachments,
            principal=current_user,
            request_id=request.request_id,
            request_claims=request_claims,
            tool_behavior=behavior,
        )
        await _schedule_agent_lab_title_generation(
            conversation,
            request.message,
            user_id=current_user.user_id,
            budget_context=current_user.runtime_budget_context,
        )
        logger.info(
            f"Created Agent Lab message: {message_id}",
            event="agent_lab_message_created",
            data={
                "session_id": session_id,
                "message_id": message_id,
                "user_id": current_user.user_id,
                "candidate_count": len(stored_response_messages),
            },
        )
        return request_owned_lab_response(
            AgentLabCreateMessageResponse(message=message),
            tasks=background_tasks,
            claims=request_claims,
            principal=current_user,
        )


@router.patch(
    "/sessions/{session_id}/messages/{message_id}/responses/{candidate_id}",
    response_model=AgentLabUpdateMessageResponse,
    dependencies=_BY_RESOURCE,
)
async def update_agent_lab_message_response(
    request: AgentLabUpdateMessageResponseRequest,
    session_id: str = Path(..., description="Agent Lab session conversation ID"),
    message_id: str = Path(..., description="Agent Lab message ID"),
    candidate_id: str = Path(..., description="Agent Lab candidate ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> AgentLabUpdateMessageResponse:
    """Mark a response whose message_id still matches the server-stored identity."""
    conversation = await require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    await agent_lab_sessions.require_writable_agent_lab_session(conversation)
    try:
        response = await write_response(
            conversation,
            message_id=message_id,
            candidate_id=candidate_id,
            expected_message_id=request.message_id,
            recommended=request.recommended,
            recommended_reason=request.recommended_reason,
        )
    except AgentLabCandidateConflict as exc:
        raise ApiError(409, ErrorCode.AGENT_LAB_CANDIDATE_CONFLICT, str(exc)) from exc
    return AgentLabUpdateMessageResponse(response=response)


@router.post(
    "/sessions/{session_id}/messages/{message_id}/responses/{candidate_id}/start",
    response_model=AgentLabUpdateMessageResponse,
    responses={
        403: {"description": "Editor access required"},
        404: {"description": "Response not found"},
        409: {"description": "Response changed, read-only, or still running"},
    },
    dependencies=_BY_RESOURCE,
)
async def start_agent_lab_message_response(
    request: AgentLabRetryMessageResponseRequest,
    session_id: Annotated[str, Path(description="Agent Lab session conversation ID")],
    message_id: Annotated[str, Path(description="Agent Lab summary message ID")],
    candidate_id: Annotated[str, Path(description="Agent Lab candidate ID")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    http_request: Request = None,  # type: ignore[assignment]
    background_tasks: BackgroundTasks = None,  # type: ignore[assignment]
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> AgentLabUpdateMessageResponse | JSONResponse:
    """Durably enqueue a saved pending lane without accepting client configuration."""
    current_user = await get_execution_principal(http_request, current_user)
    with request_lane_publication(background_tasks, current_user, credentials) as request_claims:
        conversation = await require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
        await agent_lab_sessions.require_writable_agent_lab_session(conversation)
        try:
            response = await write_response(
                conversation,
                message_id=message_id,
                candidate_id=candidate_id,
                expected_message_id=request.expected_message_id,
                start=True,
                execution_principal=current_user,
                request_claims=request_claims,
            )
        except AgentLabCandidateConflict as exc:
            raise ApiError(409, ErrorCode.AGENT_LAB_CANDIDATE_CONFLICT, str(exc)) from exc
        return request_owned_lab_response(
            AgentLabUpdateMessageResponse(response=response),
            tasks=background_tasks,
            claims=request_claims,
            principal=current_user,
        )


@router.post(
    "/sessions/{session_id}/messages/{message_id}/responses/{candidate_id}/retry",
    response_model=AgentLabUpdateMessageResponse,
    responses={
        403: {"description": "Editor access required"},
        404: {"description": "Response not found"},
        409: {"description": "Response changed, read-only, or still running"},
    },
    dependencies=_BY_RESOURCE,
)
async def retry_agent_lab_message_response(
    request: AgentLabRetryMessageResponseRequest,
    session_id: Annotated[str, Path(description="Agent Lab session conversation ID")],
    message_id: Annotated[str, Path(description="Agent Lab summary message ID")],
    candidate_id: Annotated[str, Path(description="Agent Lab candidate ID")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    http_request: Request = None,  # type: ignore[assignment]
    background_tasks: BackgroundTasks = None,  # type: ignore[assignment]
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> AgentLabUpdateMessageResponse | JSONResponse:
    """Prepare one user-requested retry without dispatching or invoking a model."""
    current_user = await get_execution_principal(http_request, current_user)
    with request_lane_publication(background_tasks, current_user, credentials) as request_claims:
        conversation = await require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
        await agent_lab_sessions.require_writable_agent_lab_session(conversation)
        try:
            response = await write_response(
                conversation,
                message_id=message_id,
                candidate_id=candidate_id,
                expected_message_id=request.expected_message_id,
                retry=True,
                execution_principal=current_user,
                request_claims=request_claims,
            )
        except AgentLabCandidateConflict as exc:
            raise ApiError(409, ErrorCode.AGENT_LAB_CANDIDATE_CONFLICT, str(exc)) from exc
        return request_owned_lab_response(
            AgentLabUpdateMessageResponse(response=response),
            tasks=background_tasks,
            claims=request_claims,
            principal=current_user,
        )


@router.get("/sessions/{session_id}/recommendation-receipts", response_model=AgentLabRecommendationHistory)
async def get_recommendation_receipts(
    session_id: str,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    before_seq: int | None = Query(default=None, ge=0),
    limit: int = Query(default=20, ge=1, le=50),
) -> AgentLabRecommendationHistory:
    await require_agent_lab_session(session_id, current_user.user_id, access_level="viewer")
    return await recommendation_history(session_id, before_seq=before_seq, limit=limit)
