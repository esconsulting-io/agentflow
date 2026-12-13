"""Lab lane intent and execution use the existing leased batch queue."""

from collections.abc import Awaitable
from dataclasses import dataclass
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession

from framework.batch.job_store import (
    BatchJobOwnership,
    JobMetadata,
    claim_job_in_session,
    create_job_in_session,
    parse_job_metadata,
)
from framework.database.base import ConversationGrantData
from framework.database.connection import get_database, require_resolved_tenant_name
from framework.domain_errors import DomainOperationError
from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from framework.execution.scoped_runtime import capture_runtime_model_policy_overlay
from framework.identity.principal import AuthenticatedPrincipal
from framework.services.agent_lab_conversations import agent_lab_lane_job_id
from framework.utils.json_types import JsonObject
from framework.utils.startup_slot import StartupSlot
from framework.workers.batch_capacity import (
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
    if not await db.verify_conversation_access(
        conversation_id, principal.user_id, required_access_level="editor", session=session
    ):
        await db.upsert_conversation_grant(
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
