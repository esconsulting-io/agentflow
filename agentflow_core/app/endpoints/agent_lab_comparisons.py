"""User-requested advisory answer comparisons and their durable receipts."""

import json
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, Request

from agentflow_core.app import agent_lab_sessions
from agentflow_core.app.agent_lab.agent_lab_comparisons import (
    ComparisonInput,
    compare_answers,
    completed_answer_texts,
    list_receipts,
)
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import RESOURCE_ACCESS, authorize
from agentflow_core.app.endpoints import agent_lab_session_state
from agentflow_core.app.endpoints.execution_principal import get_execution_principal
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.budget.contributed_context import resolve_budget_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.request_lock import RequestLockUnavailable
from agentflow_core.identity.plugin_adapter import to_plugin_auth_principal
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.agent_lab_comparisons import (
    AgentLabComparisonList,
    AgentLabComparisonReceipt,
    AgentLabComparisonRequest,
)

router = APIRouter(prefix="/agent-lab", tags=["Agent Lab"])


async def comparison_input(session_id: str, message_id: str, current_user: AuthenticatedPrincipal) -> ComparisonInput:
    conversation = await agent_lab_session_state.require_agent_lab_session(
        session_id, current_user.user_id, access_level="editor"
    )
    await agent_lab_sessions.require_writable_agent_lab_session(conversation)
    part = await ConversationService.get_conversation_part(message_id, conversation_id=session_id)
    if (
        part is None
        or part.extra_metadata.get(agent_lab_sessions.AGENT_LAB_EVENT_KEY) != agent_lab_sessions.AGENT_LAB_MESSAGE_EVENT
    ):
        raise ApiError(404, ErrorCode.AGENT_LAB_MESSAGE_NOT_FOUND, "Agent Lab message not found")
    stored_candidates = agent_lab_sessions.stored_candidates(conversation)
    candidates = {candidate.id: candidate for candidate in stored_candidates}
    if len(candidates) != len(stored_candidates):
        raise ApiError(
            409, ErrorCode.AGENT_LAB_CANDIDATE_IDENTITIES_DUPLICATED, "Agent Lab candidate identities are duplicated"
        )
    responses = agent_lab_sessions.stored_message_responses(part)
    if len({response.candidate_id for response in responses}) != len(responses):
        raise ApiError(
            409, ErrorCode.AGENT_LAB_RESPONSE_IDENTITIES_DUPLICATED, "Agent Lab response identities are duplicated"
        )
    if any(response.candidate_id not in candidates for response in responses):
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_CANDIDATE_REFERENCE_INVALID,
            "Agent Lab response references an unavailable candidate",
        )
    pairs = [
        (candidates[response.candidate_id].conversation_id, response.message_id)
        for response in responses
        if not response.observed
    ]
    texts = await completed_answer_texts(
        pairs, session_id=session_id, scope_partition_key=conversation.scope_partition_key
    )
    answers, response_ids = {}, {}
    for response in responses:
        text = (
            response.content
            if response.observed
            else texts.get((candidates[response.candidate_id].conversation_id, response.message_id))
        )
        if text and text.strip():
            answers[response.candidate_id] = text
            response_ids[response.candidate_id] = response.message_id
    if not 2 <= len(answers) <= 6:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_COMPARISON_ANSWERS_INVALID,
            "Comparison requires between two and six completed, nonempty answers",
        )
    evidence = ComparisonInput(session_id, message_id, part.content or "", answers, response_ids)
    if len(json.dumps({"prompt": evidence.prompt, "answers": evidence.answers})) > 500_000:
        raise ApiError(
            422, ErrorCode.AGENT_LAB_COMPARISON_TOO_LARGE, "These answers are too large for an advisory comparison"
        )
    return evidence


@router.post(
    "/sessions/{session_id}/messages/{message_id}/comparisons",
    response_model=AgentLabComparisonReceipt,
    dependencies=[authorize(RESOURCE_ACCESS)],
)
async def create_comparison(
    request: AgentLabComparisonRequest,
    http_request: Request,
    session_id: str,
    message_id: str,
    idempotency_key: Annotated[UUID, Header(alias="Idempotency-Key")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
) -> AgentLabComparisonReceipt:
    current_user = await get_execution_principal(http_request, current_user)
    evidence = await comparison_input(session_id, message_id, current_user)
    if current_user.runtime_budget_context is None:
        if current_user.runtime_scope_path:
            raise ApiError(
                409, ErrorCode.AGENT_LAB_BUDGET_CONTEXT_REQUIRED, "The selected scope has no trusted budget context"
            )
        funding = await resolve_budget_context(
            principal=to_plugin_auth_principal(current_user),
            tenant_name=current_user.tenant_name,
            scope_path=None,
        )
        current_user = current_user.model_copy(update={"runtime_budget_context": funding})
    try:
        return await compare_answers(evidence, principal=current_user, idempotency_key=idempotency_key)
    except RequestLockUnavailable as exc:
        raise ApiError(
            503,
            ErrorCode.AGENT_LAB_COMPARISON_ADMISSION_UNAVAILABLE,
            "Comparison admission is unavailable; no model request was started",
        ) from exc
    except ValueError as exc:
        raise ApiError(409, ErrorCode.AGENT_LAB_COMPARISON_INVALID, str(exc)) from exc


@router.get("/sessions/{session_id}/comparisons", response_model=AgentLabComparisonList)
async def list_comparisons(
    session_id: str,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    before_seq: Annotated[int | None, Query(ge=1)] = None,
) -> AgentLabComparisonList:
    """List the session's answer comparisons, newest first, one page at a time.

    Pass the returned ``next_before_seq`` as ``before_seq`` to read the next older page.
    """
    await agent_lab_session_state.require_agent_lab_session(session_id, current_user.user_id, access_level="viewer")
    receipts, next_before_seq = await list_receipts(session_id, before_seq=before_seq)
    return AgentLabComparisonList(
        receipts=receipts, next_before_seq=next_before_seq, has_more=next_before_seq is not None
    )
