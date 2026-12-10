"""Serialize human marking and server-issued retries of recorded Lab responses."""

from typing import Any, cast
from uuid import uuid4

from sqlalchemy import select

from app import agent_lab_sessions
from app.agent_lab_job_admission import claim_lane_in_session, enqueue_lane_in_session
from app.api_errors import ApiError
from app.endpoints.agent_lab_dispatch import stored_dispatch_fingerprint
from app.endpoints.shared import RecordedAgentRuntimeOverrides
from framework.database.base import ConversationData
from framework.database.connection import get_database
from framework.database.migration_models import BatchJob, Conversation, ConversationPart, ConversationRun
from framework.error_codes import ErrorCode
from framework.identity.principal import AuthenticatedPrincipal
from framework.services.agent_lab_candidate_writes import lock_candidate_configuration
from framework.services.agent_lab_conversations import agent_lab_candidate_experiment_id, agent_lab_lane_job_id
from framework.services.agent_lab_dispatch_jobs import RequestLaneClaim
from framework.services.agent_lab_tool_behavior import stored_tool_behavior
from framework.services.conversation_service import ConversationService
from framework.streaming.conversation_stream_notifications import notify_conversation_stream_changed
from framework.utils.db_session import write_scope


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
            raise ApiError(404, ErrorCode.NOT_FOUND, "Agent Lab message not found")
        if not isinstance(part.content, str):
            raise ApiError(409, ErrorCode.CONFLICT, "Agent Lab prompt is unavailable. Refresh the experiment.")
        metadata = cast(dict[str, Any], part.extra_metadata)
        responses = [agent_lab_sessions.AgentLabStoredMessageResponse.model_validate(r) for r in metadata["responses"]]
        matching = [r for r in responses if r.candidate_id == candidate_id]
        if len(matching) != 1:
            raise ApiError(404, ErrorCode.NOT_FOUND, "Agent Lab response not found")
        response = matching[0]
        receipts = dict(metadata.get("retry_receipts", {}))
        if response.message_id != expected_message_id:
            if retry and receipts.get(candidate_id) == {
                "previous_message_id": expected_message_id,
                "message_id": response.message_id,
            }:
                return response
            raise ApiError(409, ErrorCode.CONFLICT, "Agent Lab response changed. Refresh the experiment.")
        if retry or start:
            if execution_principal is None:
                raise ValueError("Lab dispatch requires its authenticated execution principal")
            if response.observed:
                raise ApiError(409, ErrorCode.CONFLICT, "The original Agent Lab response content is read-only")
            candidates = [c for c in agent_lab_sessions.stored_candidates(conversation) if c.id == candidate_id]
            if len(candidates) != 1:
                raise ApiError(409, ErrorCode.CONFLICT, "Agent Lab candidate changed. Refresh the experiment.")
            candidate = candidates[0]
            child = await session.scalar(select(Conversation).where(Conversation.id == candidate.conversation_id))
            child_data = None if child is None else db._conversation_to_data(child)
            if (
                child_data is None
                or child_data.owner_user_id != conversation.owner_user_id
                or agent_lab_candidate_experiment_id(child_data) != conversation.id
                or child_data.metadata["agent_lab"]["candidate_id"] != candidate_id
                or child_data.agent_id != candidate.agent_id
            ):
                raise ApiError(
                    409, ErrorCode.CONFLICT, "Agent Lab candidate conversation changed. Refresh the experiment."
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
            active = await session.scalar(
                select(ConversationRun.id)
                .where(
                    ConversationRun.conversation_id == candidate.conversation_id,
                    ConversationRun.status.in_(("queued", "running", "waiting_for_user")),
                )
                .limit(1)
            )
            if active is not None:
                raise ApiError(
                    409, ErrorCode.CONFLICT, "Agent Lab candidate is still running. Wait or stop it before retrying."
                )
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
                response = response.model_copy(
                    update={
                        "runtime_overrides": (
                            candidate.runtime_overrides
                            if candidate.runtime_overrides is not None
                            else RecordedAgentRuntimeOverrides()
                        )
                    }
                )
            if not start or terminal is None:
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
                        attachment_ids=[a["file_id"] for a in part.extra_metadata.get("attachments", [])],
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
        await ConversationService.add_system_event_part(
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
