"""Lab lane intent and execution use the existing leased batch queue."""

from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.agent_lab.conversations import agent_lab_lane_job_id
from agentflow_core.batch import job_store
from agentflow_core.batch.job_store import claim_job_in_session, create_job_in_session, parse_job_metadata
from agentflow_core.database.agent_lab_approvals import grant_lane_editor, save_recommendation_approval
from agentflow_core.database.base import ConversationData, ConversationGrantData
from agentflow_core.database.connection import get_database, require_resolved_tenant_name
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.conversation_store import ConversationStore
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.database.job_control.job_claim import BatchJobOwnership
from agentflow_core.domain_errors import DomainOperationError
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from agentflow_core.execution.scoped_runtime import capture_runtime_model_policy_overlay
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.job_admission import JobMetadata
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import write_scope
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.startup_slot import StartupSlot
from agentflow_core.workers.batch_capacity import (
    BatchJobCapacityLease,
    get_batch_job_background_capacity,
)

LAB_LANE_OPERATION = "agent_lab_lane"
LAB_LANE_GRANT_SOURCE = "agent_lab_lane"


@dataclass
class RequestLaneClaim:
    ownership: BatchJobOwnership
    capacity: BatchJobCapacityLease
    started: bool = False


def lane_principal_snapshot(principal: AuthenticatedPrincipal) -> JsonObject:
    snapshot = principal.model_dump(
        mode="json",
        exclude_computed_fields=True,
        exclude={"admin_tenant_name", "runtime_budget_context", "runtime_model_policy_overlay", "token_claims"},
    )
    # These are authenticated partition facts, never the bearer token or arbitrary token claims.
    snapshot["token_claims"] = {
        key: principal.token_claims[key]
        for key in ("scope_partition_enforced", "scope_partition")
        if key in principal.token_claims
    }
    return snapshot


def lane_job_metadata(
    *,
    principal: AuthenticatedPrincipal,
    session_id: str,
    summary_id: str,
    candidate_id: str,
    conversation_id: str,
    message_id: str,
    dispatch_fingerprint: str,
) -> JobMetadata:
    if principal.runtime_budget_context is None:
        raise ValueError("Lab dispatch requires its authenticated budget context")
    snapshot = lane_principal_snapshot(principal)
    return JobMetadata(
        operation=LAB_LANE_OPERATION,
        idempotency_key=agent_lab_lane_job_id(conversation_id, message_id),
        budget_context=principal.runtime_budget_context.model_dump(mode="json", by_alias=True),
        model_policy_overlay=capture_runtime_model_policy_overlay(principal),
        runtime_scope_snapshot=RuntimeScopeSnapshot.capture(principal),
        config={
            "session_id": session_id,
            "summary_id": summary_id,
            "candidate_id": candidate_id,
            "conversation_id": conversation_id,
            "message_id": message_id,
            "dispatch_fingerprint": dispatch_fingerprint,
            "principal": snapshot,
            "requested_by_user_id": principal.user_id,
        },
    )


async def enqueue_lane_in_session(
    session: AsyncSession,
    *,
    principal: AuthenticatedPrincipal,
    session_id: str,
    summary_id: str,
    candidate_id: str,
    conversation_id: str,
    message_id: str,
    dispatch_fingerprint: str,
    request_claims: list[RequestLaneClaim] | None = None,
) -> None:
    """Record the lane intent; the caller has authorized ``principal`` as an editor of the parent Lab session.

    Candidate conversations belong to the session owner. A session editor who dispatches a lane receives editor
    access to that lane's conversation in the same transaction, because the run continues that conversation as them.
    """
    existing = await create_job_in_session(
        session,
        job_id=agent_lab_lane_job_id(conversation_id, message_id),
        user_id=principal.user_id,
        items=[],
        metadata=lane_job_metadata(
            principal=principal,
            session_id=session_id,
            summary_id=summary_id,
            candidate_id=candidate_id,
            conversation_id=conversation_id,
            message_id=message_id,
            dispatch_fingerprint=dispatch_fingerprint,
        ),
    )
    if existing is not None:
        config = parse_job_metadata(existing).get("config")
        if not isinstance(config, dict) or any(
            config.get(key) != value
            for key, value in {
                "session_id": session_id,
                "summary_id": summary_id,
                "candidate_id": candidate_id,
                "conversation_id": conversation_id,
                "message_id": message_id,
                "dispatch_fingerprint": dispatch_fingerprint,
            }.items()
        ):
            raise DomainOperationError(
                "conflict", "Existing Lab dispatch belongs to a different recorded configuration"
            )
    if existing is not None and existing["status"] in {"failed", "cancelled"}:
        raise DomainOperationError("conflict", "Lab dispatch failed or stopped. Use Retry to request a new attempt.")

    db = await get_database()
    if not await ConversationGrantStore(db).verify_conversation_access(
        conversation_id, principal.user_id, required_access_level="editor", session=session
    ):
        await ConversationGrantStore(db).upsert_conversation_grant(
            ConversationGrantData(
                conversation_id=conversation_id,
                grantee_type="user",
                grantee_id=principal.user_id,
                access_level="editor",
                grant_source=LAB_LANE_GRANT_SOURCE,
                granted_by_user_id=principal.user_id,
            ),
            session=session,
        )

    if request_claims is not None:
        await claim_lane_in_session(
            session,
            job_id=agent_lab_lane_job_id(conversation_id, message_id),
            tenant_id=principal.tenant_name,
            request_claims=request_claims,
        )


async def claim_lane_in_session(
    session: AsyncSession, *, job_id: str, request_claims: list[RequestLaneClaim], tenant_id: str | None = None
) -> None:
    """Claim a queued lane job in ``session``; capacity is counted against ``tenant_id`` or the bound tenant."""
    tenant = tenant_id or require_resolved_tenant_name()
    capacity = get_batch_job_background_capacity().try_acquire(tenant=tenant, operation=LAB_LANE_OPERATION)
    if capacity is None:
        raise DomainOperationError("capacity", "Agent Lab is at execution capacity. Retry the action shortly.")
    try:
        ownership = await claim_job_in_session(session, job_id)
        if ownership is None:
            capacity.release()
        else:
            request_claims.append(RequestLaneClaim(ownership, capacity))
    except BaseException:
        capacity.release()
        raise


async def commit_agent_lab_recommendation_approval(
    *,
    session_id: str,
    owner_user_id: str,
    agent_id: str,
    child_id: str,
    child_title: str,
    child_origin_id: str,
    child_metadata: JsonObject,
    session_metadata: JsonObject,
    expected_agent_lab_metadata: JsonObject,
    message_id: str,
    message_responses: list[JsonObject],
    lane_dispatch: JobMetadata | None = None,
    request_claims: list[RequestLaneClaim] | None = None,
) -> tuple[ConversationData, ConversationData] | None:
    """Commit the approval, lane grant, durable job and optional request claim atomically."""
    db = await get_database()
    now = utc_now_aware()
    async with write_scope(db, None) as session:
        saved = await save_recommendation_approval(
            session,
            session_id=session_id,
            owner_user_id=owner_user_id,
            agent_id=agent_id,
            child_id=child_id,
            child_title=child_title,
            child_origin_id=child_origin_id,
            child_metadata=child_metadata,
            session_metadata=session_metadata,
            expected_agent_lab_metadata=expected_agent_lab_metadata,
            message_id=message_id,
            message_responses=message_responses,
            now=now,
        )
        if not saved:
            return None
        if lane_dispatch is not None:
            config = lane_dispatch.config
            if config is None or not isinstance(config.get("requested_by_user_id"), str):
                raise ValueError("Lab approval dispatch requires its actual actor")
            actor = config["requested_by_user_id"]
            if actor != owner_user_id:
                grant_lane_editor(session, child_id, actor, now)
            if lane_dispatch.idempotency_key is None:
                raise ValueError("Lab approval dispatch requires its durable identity")
            await job_store.create_job_in_session(
                session, job_id=lane_dispatch.idempotency_key, user_id=actor, items=[], metadata=lane_dispatch
            )
            if request_claims is not None:
                await claim_lane_in_session(
                    session, job_id=lane_dispatch.idempotency_key, request_claims=request_claims
                )

    await notify_conversation_stream_changed(session_id)
    await notify_conversation_stream_changed(child_id)
    parent_data = await ConversationStore(db).get_conversation(session_id)
    child_data = await ConversationStore(db).get_conversation(child_id)
    if parent_data is None or child_data is None:
        raise RuntimeError("Agent Lab approval committed but its conversation could not be reloaded")
    return parent_data, child_data


class LabLaneJobProcessor(Protocol):
    def __call__(
        self, *, job_id: str, request_payload: JsonObject, tenant_id: str, user_id: str | None
    ) -> Awaitable[None]: ...


lab_lane_processor_slot: StartupSlot[LabLaneJobProcessor] = StartupSlot(
    missing="No Lab lane job processor is registered; app startup registers it"
)


def register_lab_lane_job_processor(processor: LabLaneJobProcessor) -> None:
    lab_lane_processor_slot.set(processor)


def lab_lane_job_processor() -> LabLaneJobProcessor:
    return lab_lane_processor_slot.get()
