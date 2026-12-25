"""Serialize human marking and server-issued retries of recorded Lab responses."""

from typing import Any, cast
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_lab.conversations import agent_lab_lane_job_id
from agentflow_core.agent_lab.tool_behavior import stored_tool_behavior
from agentflow_core.app import agent_lab_sessions
from agentflow_core.app.agent_lab.agent_lab_candidate_writes import lock_candidate_child, lock_candidate_configuration
from agentflow_core.app.agent_lab_job_admission import claim_lane_in_session, enqueue_lane_in_session
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.agent_lab_dispatch import stored_dispatch_fingerprint
from agentflow_core.app.endpoints.shared import RecordedAgentRuntimeOverrides
from agentflow_core.conversations.system_events import SystemEventStore
from agentflow_core.database.base import ConversationData
from agentflow_core.database.connection import get_database
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.database.migration_models import BatchJob, ConversationPart, ConversationRun
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.utils.db_session import write_scope
from agentflow_core.workers.agent_lab_dispatch_jobs import RequestLaneClaim


async def write_response(
    conversation: ConversationData,
    *,
    message_id: str,
    candidate_id: str,
    expected_message_id: str,
    retry: bool = False,
    start: bool = False,
    execution_principal: AuthenticatedPrincipal | None = None,
    request_claims: list[RequestLaneClaim] | None = None,
    recommended: bool | None = None,
    recommended_reason: str | None = None,
) -> agent_lab_sessions.AgentLabStoredMessageResponse:
    """Lock the recorded identity and publish each accepted dispatch in this transaction.

    Repeated actions reuse a queued intent. Only a terminal run or dispatch can
    rotate the response identity; marking never accepts a client-authored ID.
    """
    db = await get_database()
    # Boundary: the stream notification below must follow this function's own commit.
    async with write_scope(db, None) as session:
        await lock_candidate_configuration(session, conversation)
        part = await session.scalar(
            select(ConversationPart)
            .where(
                ConversationPart.id == message_id,
                ConversationPart.conversation_id == conversation.id,
                ConversationPart.part_type == "system_event",
                ConversationPart.parent_call_id.is_(None),
                ConversationPart.replaced_at.is_(None),
            )
            .with_for_update()
        )
        if part is None or part.extra_metadata.get("agent_lab_event") != "message":
            raise ApiError(404, ErrorCode.AGENT_LAB_MESSAGE_NOT_FOUND, "Agent Lab message not found")
        if not isinstance(part.content, str):
            raise ApiError(
                409, ErrorCode.AGENT_LAB_PROMPT_UNAVAILABLE, "Agent Lab prompt is unavailable. Refresh the experiment."
            )
        metadata = cast(dict[str, Any], part.extra_metadata)
        responses = [agent_lab_sessions.AgentLabStoredMessageResponse.model_validate(r) for r in metadata["responses"]]
        matching = [r for r in responses if r.candidate_id == candidate_id]
        if len(matching) != 1:
            raise ApiError(404, ErrorCode.AGENT_LAB_RESPONSE_NOT_FOUND, "Agent Lab response not found")
        response = matching[0]
        receipts = dict(metadata.get("retry_receipts", {}))
        if response.message_id != expected_message_id:
            if retry and receipts.get(candidate_id) == {
                "previous_message_id": expected_message_id,
                "message_id": response.message_id,
            }:
                return response
            raise ApiError(
                409, ErrorCode.AGENT_LAB_RESPONSE_CHANGED, "Agent Lab response changed. Refresh the experiment."
            )
        if retry or start:
            if execution_principal is None:
                raise ValueError("Lab dispatch requires its authenticated execution principal")
            if response.observed:
                raise ApiError(
                    409,
                    ErrorCode.AGENT_LAB_ORIGINAL_RESPONSE_READONLY,
                    "The original Agent Lab response content is read-only",
                )
            candidates = [c for c in agent_lab_sessions.stored_candidates(conversation) if c.id == candidate_id]
            if len(candidates) != 1:
                raise ApiError(
                    409, ErrorCode.AGENT_LAB_CANDIDATE_CONFLICT, "Agent Lab candidate changed. Refresh the experiment."
                )
            candidate = candidates[0]
            child = await lock_candidate_child(
                session, conversation, candidate_id=candidate_id, conversation_id=candidate.conversation_id
            )
            if child.agent_id != candidate.agent_id:
                raise ApiError(
                    409,
                    ErrorCode.AGENT_LAB_CONVERSATION_CHANGED,
                    "Agent Lab candidate conversation changed. Refresh the experiment.",
                )
            job = await session.scalar(
                select(BatchJob)
                .where(BatchJob.id == agent_lab_lane_job_id(candidate.conversation_id, response.message_id))
                .with_for_update()
            )
            if job is not None and job.status in ("queued", "processing"):
                if (
                    request_claims is not None
                    and cast(str, job.status) == "queued"
                    and cast(str, job.created_by_user_id) == execution_principal.user_id
                ):
                    await claim_lane_in_session(
                        session,
                        job_id=cast(str, job.id),
                        tenant_id=execution_principal.tenant_name,
                        request_claims=request_claims,
                    )
                return response
            await _require_idle_candidate(session, candidate.conversation_id)
            terminal = await session.scalar(
                select(ConversationRun.id)
                .where(
                    ConversationRun.conversation_id == candidate.conversation_id,
                    ConversationRun.message_id == response.message_id,
                    ConversationRun.status.in_(("completed", "failed", "cancelled")),
                )
                .limit(1)
            )
            if retry and (terminal is not None or job is not None):
                next_id = f"labretry_{uuid4().hex}"
                receipts[candidate_id] = {"previous_message_id": response.message_id, "message_id": next_id}
                response = response.model_copy(update={"message_id": next_id})
            if response.runtime_overrides is None:
                recorded = candidate.runtime_overrides
                response = response.model_copy(
                    update={"runtime_overrides": RecordedAgentRuntimeOverrides() if recorded is None else recorded}
                )
            if not start or terminal is None:
                fingerprints = await agent_lab_sessions.dispatched_source_fingerprints(
                    conversation, [candidate.agent_id], session=session
                )
                response = response.model_copy(update={"source_config_fingerprint": fingerprints[candidate.agent_id]})
                await enqueue_lane_in_session(
                    session,
                    principal=execution_principal,
                    session_id=conversation.id,
                    summary_id=message_id,
                    candidate_id=candidate_id,
                    conversation_id=candidate.conversation_id,
                    message_id=response.message_id,
                    request_claims=request_claims,
                    dispatch_fingerprint=stored_dispatch_fingerprint(
                        candidate,
                        response,
                        prompt=part.content,
                        attachment_ids=agent_lab_sessions.stored_attachment_ids(part),
                        tool_behavior=stored_tool_behavior(cast(dict[str, Any], part.extra_metadata)),
                    ),
                )
            if retry:
                # The previous human choice no longer describes the retried comparison.
                responses = [r.model_copy(update={"recommended": False, "recommended_reason": None}) for r in responses]
                response = response.model_copy(update={"recommended": False, "recommended_reason": None})
        elif recommended is not None:
            if recommended:
                responses = [r.model_copy(update={"recommended": False, "recommended_reason": None}) for r in responses]
            response = response.model_copy(
                update={"recommended": recommended, "recommended_reason": recommended_reason if recommended else None}
            )
        responses = [response if r.candidate_id == candidate_id else r for r in responses]
        await SystemEventStore.add_system_event_part(
            conversation_id=conversation.id,
            content=part.content,
            part_id=message_id,
            extra_metadata={
                **metadata,
                "responses": [r.model_dump(exclude_none=True) for r in responses],
                **({"retry_receipts": receipts} if retry else {}),
            },
            session=session,
        )
    await notify_conversation_stream_changed(conversation.id)
    return response


async def _require_idle_candidate(session: AsyncSession, conversation_id: str) -> None:
    active = await session.scalar(
        select(ConversationRun.id)
        .where(
            ConversationRun.conversation_id == conversation_id,
            ConversationRun.status.in_(("queued", "running", "waiting_for_user")),
        )
        .limit(1)
    )
    if active is not None:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_CANDIDATE_RUNNING,
            "Agent Lab candidate is still running. Wait or stop it before retrying.",
        )
