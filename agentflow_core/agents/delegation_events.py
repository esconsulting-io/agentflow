"""Native delegation event state, owned by the existing fenced background job."""

from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import json
from types import MappingProxyType
from typing import Any, Literal, NoReturn, cast
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.engine import CursorResult
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from agentflow_core.batch._delegation_event_access import (
    _authorized_target_scope,
    _DelegationTargetAccess,
    _lock_owned_target,
    _locked_current_delegation,
)
from agentflow_core.batch.job_cancellation import _mark_cancelled_with_cascade_in_session
from agentflow_core.batch.subtree_cancellation import (
    BackgroundCancellationSource,
    enqueue_subtree_cancellation_job_in_session,
    read_subtree_cancellation_results,
    schedule_subtree_cancellation,
)
from agentflow_core.cancellation import OperationCancelled, deliver_call_cancellation, wait_for_call_inactive
from agentflow_core.config.settings import settings as config_settings
from agentflow_core.context.tool_context import get_auth_principal, get_tenant_id, get_user_id
from agentflow_core.database.connection import tenant_session_scope, tenant_write_scope
from agentflow_core.database.job_control.job_claim import BatchJobClaimLost, BatchJobOwnership, current_job_claim
from agentflow_core.database.job_control.job_identity import SUBTREE_CANCELLATION_OPERATION
from agentflow_core.database.migration_models import BatchJob, ConversationPart
from agentflow_core.database.response_write_fences import seal_job_writer_in_session
from agentflow_core.execution.delegation_event_contract import (
    DelegatedExecutionTarget,
    DelegationCancellationReceipt,
    DelegationEventConflict,
    DelegationEventReceipt,
    DelegationEventState,
)
from agentflow_core.execution.delegation_events import DelegationParked, DelegationResumeState
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.runtime_context import ToolRuntimeContext
from agentflow_core.execution.runtime_partition import current_runtime_scope_partition
from agentflow_core.execution_contract import build_execution_part_id, build_execution_response_part_id
from agentflow_core.models.turn_budget import parse_turn_budget_checkpoint
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.usage_context import get_agent_id
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.principal_ref import parse_canonical_principal_id

logger = get_logger()


async def bind_current_delegation_event_target(*, runtime: ToolRuntimeContext) -> DelegatedExecutionTarget:
    """Reserve an inert one-shot slot for this real, persisted creating tool call.

    Reservation does not arm an external listener or park or resume the worker.
    Only its current processing claim may reserve it; target coordinates alone
    confer no authority. No transcript snapshot is copied into job metadata.
    """
    async with _locked_current_delegation(runtime) as (session, job, metadata, creator):
        checkpoint = runtime.execution.turn_budget_checkpoint
        if checkpoint is None:
            raise PermissionError("Event binding requires the actual executor-owned model-round checkpoint")
        checkpoint = _validated_turn_budget_checkpoint(checkpoint)
        claim = current_job_claim()
        assert claim is not None  # Proven by _locked_current_delegation.
        config = metadata["config"]
        creator_part_id = creator.id
        if "event_wait" in config:
            slot = config["event_wait"]
            if not isinstance(slot, dict):
                raise ValueError("Invalid persisted delegation event binding")
            if (
                slot["creator_part_id"] != creator_part_id
                or slot["executing_agent_id"] != runtime.identity.agent_id
                or slot["state"] != "bound"
            ):
                raise DelegationEventConflict("This one-shot delegation already has an event binding")
            claim.native_wait_registered.set()
            return DelegatedExecutionTarget(type="delegated_execution", task_id=job.id, binding_id=slot["binding_id"])
        target = DelegatedExecutionTarget(type="delegated_execution", task_id=job.id, binding_id=str(uuid4()))
        job.job_metadata = {
            **metadata,
            "config": {
                **config,
                "event_wait": {
                    "binding_id": target.binding_id,
                    "state": "bound",
                    "creator_part_id": creator_part_id,
                    "executing_agent_id": runtime.identity.agent_id,
                    "turn_budget_checkpoint": checkpoint,
                },
            },
        }
        claim.native_wait_registered.set()
        return target


async def park_current_delegation_for_event(
    *, binding_id: str, timeout_seconds: int, runtime: ToolRuntimeContext
) -> NoReturn:
    """Commit the wait intent, then unwind while retaining the live worker claim.

    The processor queues this same job only after the runner is drained and
    deregistered. An event arriving during unwind is retained in the slot.
    """
    if type(timeout_seconds) is not int or not 1 <= timeout_seconds <= 86400:
        raise ValueError("timeout_seconds must be an integer from 1 to 86400")
    async with _locked_current_delegation(runtime) as (session, job, metadata, request):
        target = DelegatedExecutionTarget(type="delegated_execution", task_id=job.id, binding_id=binding_id)
        if cast(str, request.tool_name) != "wait_for_event":
            raise PermissionError("Event parking requires its persisted wait_for_event request")
        if not isinstance(request.input_data, dict) or request.input_data.get("binding_id") != target.binding_id:
            raise PermissionError("Event parking must match its persisted wait arguments")
        slot = metadata["config"]["event_wait"]
        if not isinstance(slot, dict):
            raise ValueError("Invalid persisted delegation event binding")
        if slot["binding_id"] != target.binding_id or slot["executing_agent_id"] != runtime.identity.agent_id:
            raise PermissionError("Delegation event binding was not found")
        if slot["state"] != "bound":
            raise DelegationEventConflict("This one-shot event binding has already waited")
        await _require_completed_creator(session, metadata["config"], slot)
        checkpoint = runtime.execution.turn_budget_checkpoint
        if checkpoint is None:
            raise PermissionError("Event parking requires the actual executor-owned model-round checkpoint")
        slot = {
            **slot,
            "state": "parked",
            "wait_part_id": request.id,
            "deadline": (datetime.now(timezone.utc) + timedelta(seconds=timeout_seconds)).isoformat(),
            "turn_budget_checkpoint": _validated_turn_budget_checkpoint(checkpoint),
        }
        job.job_metadata = {**metadata, "config": {**metadata["config"], "event_wait": slot}}
        task_id = job.id
    raise DelegationParked(task_id)


async def queue_drained_delegation_wait(claim: BatchJobOwnership, *, session: AsyncSession | None = None) -> None:
    """Queue the parked invocation only after its actual runner deregistered.

    A crash before this transition stays on existing expired-claim recovery.
    A concurrent Stop wins by changing the claim/status; it is never undone.
    A caller that passes ``session`` joins its open transaction and owns the commit.
    """
    async with tenant_write_scope(session) as write_session:
        job = await write_session.scalar(
            sa.select(BatchJob)
            .where(
                BatchJob.id == claim.job_id,
                BatchJob.status == "processing",
                BatchJob.claim_token == claim.token,
                BatchJob.claim_generation == claim.generation,
                BatchJob.claim_owner_id == claim.owner_id,
                BatchJob.lease_expires_at > sa.func.clock_timestamp(),
            )
            .with_for_update()
        )
        if job is None:
            return
        slot = cast(dict[str, Any], job.job_metadata)["config"]["event_wait"]
        if not isinstance(slot, dict) or slot["state"] != "parked":
            raise ValueError("Only a persisted native event wait can be queued after drain")
        deadline = datetime.fromisoformat(slot["deadline"])
        if deadline.tzinfo is None:
            raise ValueError("Native event wait deadline must include its timezone")

        await seal_job_writer_in_session(write_session, claim, outcome="parked")
        job.status = "queued"
        job.run_after = None if "delivery" in slot else deadline
        job.started_at = None
        job.completed_at = None
        job.error = None
        job.claim_token = None
        job.claim_started_at = None
        job.claim_owner_id = None
        job.lease_expires_at = None
        job.heartbeat_at = None


async def prepare_delegation_event_resume(
    claim: BatchJobOwnership, *, session: AsyncSession | None = None
) -> DelegationResumeState:
    """Complete the exact saved wait pair before existing scoped history rebuild.

    Called only when the claim UPDATE saw a native slot. No ToolRuntime is
    synthesized, no external work is repeated, and no arbitrary history is
    used if the canonical creator or wait parts cannot be proven.

    A caller that passes ``session`` joins its open transaction and owns the commit of
    the completed wait; the wait is marked registered before that commit.
    """
    if claim.native_event_binding_id is None:
        raise ValueError("Claimed native event wait has no binding identity")
    target = DelegatedExecutionTarget(
        type="delegated_execution", task_id=claim.job_id, binding_id=claim.native_event_binding_id
    )
    async with _authorized_target_scope(target, claim=claim) as access, tenant_write_scope(session) as write_session:
        job, metadata, slot = await _lock_owned_target(write_session, target, access=access, claim=claim)
        resume_state = DelegationResumeState(
            claim.job_id,
            claim.token,
            claim.generation,
            MappingProxyType(_validated_turn_budget_checkpoint(slot["turn_budget_checkpoint"])),
        )
        config = metadata["config"]
        if slot["state"] == "cancelled":
            raise DelegationEventConflict("Native event wait was cancelled")
        await _require_completed_creator(write_session, config, slot)
        if slot["state"] == "bound":
            claim.native_wait_registered.set()
            return resume_state
        request_id = slot["wait_part_id"]
        request = await write_session.scalar(
            sa.select(ConversationPart).where(
                ConversationPart.id == request_id,
                ConversationPart.conversation_id == config["conversation_id"],
                ConversationPart.parent_call_id == config["tool_call_id"],
                ConversationPart.root_call_id == config["root_call_id"],
                ConversationPart.part_type == "tool_request",
                ConversationPart.replaced_at.is_(None),
            )
        )
        if request is None or cast(str, request.id) != build_execution_part_id(
            request.conversation_id, request.call_id
        ):
            raise DelegationEventConflict("Native event recovery requires its exact persisted tool request")
        response_id = build_execution_response_part_id(request.id)
        if cast(str, request.tool_name) != "wait_for_event":
            raise DelegationEventConflict("Native event recovery requires its original wait_for_event call")
        resume_state = replace(resume_state, wait_request_part_id=cast(str, request.id))
        if slot["state"] in {"delivered", "expired"}:
            if cast(str, request.status) != "completed":
                raise DelegationEventConflict("Native event result does not match its completed wait")
            response = await write_session.scalar(
                sa.select(ConversationPart).where(
                    ConversationPart.id == response_id,
                    ConversationPart.part_type == "tool_response",
                    ConversationPart.conversation_id == request.conversation_id,
                    ConversationPart.call_id == request.call_id,
                    ConversationPart.parent_call_id == request.parent_call_id,
                    ConversationPart.root_call_id == request.root_call_id,
                    ConversationPart.tool_name == "wait_for_event",
                    ConversationPart.status == "completed",
                    ConversationPart.replaced_at.is_(None),
                )
            )
            if (
                response is None
                or slot["response_part_id"] != response_id
                or not isinstance(response.output_data, dict)
                or cast(dict[str, Any], response.output_data).get("status") != slot["state"]
            ):
                raise DelegationEventConflict("Native event recovery has no canonical completed wait result")
            if slot["state"] == "delivered":
                delivery = slot["delivery"]
                if (
                    cast(dict[str, Any], response.output_data).get("delivery_id") != delivery["id"]
                    or _event_digest(response.output_data["event"]) != delivery["digest"]
                ):
                    raise DelegationEventConflict("Native event result does not match its admitted delivery")
            elif cast(dict[str, Any], response.output_data) != {"status": "expired", "event": None}:
                raise DelegationEventConflict("Native event result does not match its expired wait")
            claim.native_wait_registered.set()
            return resume_state
        if slot["state"] != "parked" or cast(str, request.status) != "running":
            raise DelegationEventConflict("Native event wait cannot resume")
        deadline = datetime.fromisoformat(slot["deadline"])
        if deadline.tzinfo is None:
            raise ValueError("Native event wait deadline must include its timezone")
        delivery = slot.get("delivery")
        if "delivery" in slot and not isinstance(delivery, dict):
            raise ValueError("Invalid persisted native event delivery")
        if delivery is None and datetime.now(timezone.utc) < deadline:
            raise DelegationParked(claim.job_id)
        result = (
            {"status": "delivered", "delivery_id": delivery["id"], "event": delivery["event"]}
            if delivery is not None
            else {"status": "expired", "event": None}
        )
        response = await ExecutionService.complete_execution_part(
            request.id, output_data=result, status="completed", session=write_session
        )
        if response is None or response.id != response_id:
            raise DelegationEventConflict("Native event recovery could not persist its canonical wait result")
        slot = {**slot, "state": result["status"], "response_part_id": response_id}
        if delivery is not None:
            # The complete event now lives in the owned canonical tool result;
            # retain the stable delivery identity/digest for duplicate receipts.
            slot["delivery"] = {"id": delivery["id"], "digest": delivery["digest"]}
        job.job_metadata = {**metadata, "config": {**config, "event_wait": slot}}
    claim.native_wait_registered.set()
    return resume_state


async def _require_completed_creator(session: AsyncSession, config: dict[str, Any], slot: dict[str, Any]) -> None:
    creator = aliased(ConversationPart)
    response = aliased(ConversationPart)
    row = (
        await session.execute(
            sa.select(creator.id, creator.call_id)
            .join(
                response,
                sa.and_(
                    response.id == build_execution_response_part_id(slot["creator_part_id"]),
                    response.part_type == "tool_response",
                    response.conversation_id == creator.conversation_id,
                    response.call_id == creator.call_id,
                    response.parent_call_id == creator.parent_call_id,
                    response.root_call_id == creator.root_call_id,
                    response.tool_name == creator.tool_name,
                    response.status == "completed",
                    response.replaced_at.is_(None),
                ),
            )
            .where(
                creator.id == slot["creator_part_id"],
                creator.conversation_id == config["conversation_id"],
                creator.parent_call_id == config["tool_call_id"],
                creator.root_call_id == config["root_call_id"],
                creator.part_type == "tool_request",
                creator.status == "completed",
                creator.replaced_at.is_(None),
            )
        )
    ).one_or_none()
    if row is None or row.id != build_execution_part_id(config["conversation_id"], row.call_id):
        raise DelegationEventConflict("Native event creator has no canonical completed result")


def _validated_turn_budget_checkpoint(checkpoint: Mapping[str, int | bool]) -> dict[str, int | bool]:
    parse_turn_budget_checkpoint(checkpoint)
    return dict(checkpoint)


async def save_delegation_turn_budget_checkpoint(
    claim: BatchJobOwnership, checkpoint: Mapping[str, int | bool], *, session: AsyncSession | None = None
) -> None:
    """Checkpoint only the actual native invocation under its current owned claim.

    The per-attempt registration signal only avoids ordinary-job I/O. It is
    never authority; the database claim, actor, tenant and native slot must
    all still match on every pre-model/refund write. Equal checkpoints retain
    that lock/authority check without rewriting the metadata row.
    """
    checkpoint = _validated_turn_budget_checkpoint(checkpoint)
    user_id, tenant_id, agent_id = get_user_id(), get_tenant_id(), get_agent_id()
    if not user_id or not tenant_id or not agent_id:
        raise PermissionError("Native turn-budget persistence requires its authenticated execution scope")
    async with tenant_write_scope(session) as write_session:
        updated = await write_session.execute(
            sa.text("""
                WITH owned AS MATERIALIZED (
                    SELECT id,metadata FROM batch_jobs WHERE id = :job_id AND status = 'processing'
                  AND claim_token = :claim_token AND claim_generation = :claim_generation
                  AND claim_owner_id = :claim_owner_id AND lease_expires_at > clock_timestamp()
                  AND created_by_user_id = :user_id
                  AND operation = 'sub_agent_async'
                  AND jsonb_typeof(metadata->'config'->'event_wait') = 'object'
                  AND metadata->'config'->'event_wait'->>'state' IN ('bound', 'parked', 'delivered', 'expired')
                  AND metadata->'config'->'event_wait'->>'executing_agent_id' = :agent_id
                  AND metadata->'config'->'event_wait'->>'binding_id'
                      ~ '^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$'
                  FOR UPDATE
                ), changed AS (
                    UPDATE batch_jobs b SET metadata=jsonb_set(
                        owned.metadata,'{config,event_wait,turn_budget_checkpoint}',CAST(:checkpoint AS jsonb))
                    FROM owned WHERE b.id=owned.id AND
                        owned.metadata #> '{config,event_wait,turn_budget_checkpoint}'
                            IS DISTINCT FROM CAST(:checkpoint AS jsonb)
                    RETURNING b.id
                ) SELECT id FROM owned
            """),
            {
                "checkpoint": json.dumps(checkpoint),
                "job_id": claim.job_id,
                "claim_token": claim.token,
                "claim_generation": claim.generation,
                "claim_owner_id": claim.owner_id,
                "user_id": user_id,
                "tenant_id": tenant_id,
                "agent_id": agent_id,
            },
        )
        if updated.scalar_one_or_none() is None:
            raise BatchJobClaimLost("Native turn-budget persistence lost its owned invocation")


def _event_digest(event: dict[str, Any]) -> str:
    if not isinstance(event, dict):
        raise ValueError("Native event delivery must be an object")
    return hashlib.sha256(
        json.dumps(event, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()
    ).hexdigest()


def _delegated_job_status(status: str) -> Literal["queued", "processing", "completed", "failed", "cancelled"]:
    """A delegated invocation's job status; provider-batch statuses never apply to one."""
    if status == "queued" or status == "processing" or status == "completed":
        return status
    if status == "failed" or status == "cancelled":
        return status
    raise ValueError(f"Delegated invocation job has status {status!r}, which no invocation reaches")


async def inspect_delegation_event_target(
    target: DelegatedExecutionTarget, *, session: AsyncSession | None = None
) -> DelegationEventState:
    """Validate a target for authoring without dispatching or changing wait state."""
    async with _authorized_target_scope(target) as access, tenant_session_scope(session) as read_session:
        job, _metadata, slot = await _lock_owned_target(read_session, target, access=access)
        deadline = datetime.fromisoformat(slot["deadline"]) if "deadline" in slot else None
        if deadline is not None and deadline.tzinfo is None:
            raise ValueError("Native event wait deadline must include its timezone")
        return DelegationEventState(
            **target.model_dump(),
            state=slot["state"],
            job_status=_delegated_job_status(job.status),
            accepts_event=(
                job.status in {"queued", "processing"}
                and slot["state"] in {"bound", "parked"}
                and "delivery" not in slot
                and (deadline is None or datetime.now(timezone.utc) < deadline)
            ),
            deadline=deadline,
            runtime_identity=access.identity,
            execution_actor=parse_canonical_principal_id(access.identity.principal_id),
        )


async def deliver_delegation_event(
    *,
    target: DelegatedExecutionTarget,
    delivery_id: str,
    event: JsonObject,
    session: AsyncSession | None = None,
) -> DelegationEventReceipt:
    """Commit one event and a due wake on the existing job, never a new invocation.

    A caller that passes ``session`` joins its open transaction and owns that commit.
    """
    if not delivery_id or delivery_id != delivery_id.strip() or len(delivery_id) > 255:
        raise ValueError("delivery_id must be an exact identifier of at most 255 characters")
    digest = _event_digest(event)
    async with _authorized_target_scope(target) as access, tenant_write_scope(session) as write_session:
        job, metadata, slot = await _lock_owned_target(write_session, target, access=access)
        if "delivery" in slot:
            prior = slot["delivery"]
            if not isinstance(prior, dict):
                raise ValueError("Invalid persisted native event delivery")
            if prior["id"] != delivery_id or prior["digest"] != digest:
                raise DelegationEventConflict("This one-shot binding already admitted a different delivery")
            if slot["state"] not in {"bound", "parked", "delivered"}:
                raise DelegationEventConflict("This one-shot binding no longer accepts event delivery")
            return DelegationEventReceipt(
                **target.model_dump(),
                delivery_id=delivery_id,
                duplicate=True,
                status="delivered" if slot["state"] == "delivered" else "accepted",
            )
        if job.status not in {"queued", "processing"} or slot["state"] not in {"bound", "parked"}:
            raise DelegationEventConflict("This one-shot binding no longer accepts event delivery")
        if "deadline" in slot:
            deadline = datetime.fromisoformat(slot["deadline"])
            if deadline.tzinfo is None:
                raise ValueError("Native event wait deadline must include its timezone")
            if datetime.now(timezone.utc) >= deadline:
                raise DelegationEventConflict("This one-shot binding has expired")
        slot = {**slot, "delivery": {"id": delivery_id, "digest": digest, "event": event}}
        job.job_metadata = {**metadata, "config": {**metadata["config"], "event_wait": slot}}
        if slot["state"] == "parked" and cast(str, job.status) == "queued":
            job.run_after = None
        return DelegationEventReceipt(
            **target.model_dump(), delivery_id=delivery_id, duplicate=False, status="accepted"
        )


async def cancel_delegation_event_target(
    target: DelegatedExecutionTarget, *, authority: Literal["owner", "tenant_admin"]
) -> DelegationCancellationReceipt:
    if authority not in {"owner", "tenant_admin"}:
        raise ValueError("Invalid cancellation authority")
    async with _authorized_target_scope(target, cancellation_authority=authority) as access:
        return await _cancel_delegation_event_target(target, authority=authority, access=access)


async def _proven_delegation_stop_status(
    target: DelegatedExecutionTarget,
    *,
    tenant_id: str,
    execution_user_id: str,
    stop_job_id: str,
    expected_stop_config: dict[str, Any],
    session: AsyncSession | None = None,
) -> Literal["STOPPING", "STOPPED", "UNKNOWN"]:
    """Deliver the Stop signal, then report STOPPED only for a proven drain of the exact Stop job."""
    delivered = await deliver_call_cancellation(target.task_id, tenant=tenant_id, user_id=execution_user_id)
    if not config_settings.REDIS_URL or not delivered:
        return "UNKNOWN"
    status: Literal["STOPPING", "STOPPED", "UNKNOWN"] = "STOPPING"
    try:
        inactive = await wait_for_call_inactive(target.task_id, timeout=0, require_visibility=True)
    except OperationCancelled:
        inactive = False
        status = "UNKNOWN"
    async with tenant_session_scope(session) as read_session:
        outcomes = await read_subtree_cancellation_results(read_session, [stop_job_id], user_id=execution_user_id)
    outcome = outcomes.get(stop_job_id)
    if outcome is None:
        return "UNKNOWN"
    stop_metadata = outcome["metadata"]
    if not isinstance(stop_metadata, dict) or stop_metadata.get("config") != expected_stop_config:
        return "UNKNOWN"
    if outcome["status"] == "completed":
        if outcome["item_count"] != 1 or outcome["completed_count"] != 1:
            return "UNKNOWN"
        if inactive:
            return "STOPPED"
    elif outcome["status"] not in {"queued", "processing"}:
        return "UNKNOWN"
    return status


async def _cancel_delegation_event_target(
    target: DelegatedExecutionTarget,
    *,
    authority: Literal["owner", "tenant_admin"],
    access: _DelegationTargetAccess,
    session: AsyncSession | None = None,
) -> DelegationCancellationReceipt:
    """Commit Stop before signalling, then report only an actually proven drain.

    The HTTP boundary captures ``authority`` using the existing signed admin
    guard. Workers revalidate the owned source and its exact Stop-job backlink;
    possession of a binding never authorizes cancellation of another user.

    A caller that passes ``session`` joins its open transaction, so the Stop is not
    committed here: the low-latency start and the signal are skipped (the batch worker
    recovers the queued Stop job) and the receipt reports ``UNKNOWN``.
    """
    if authority not in {"owner", "tenant_admin"}:
        raise ValueError("Invalid cancellation authority")
    principal = get_auth_principal()
    tenant_id = get_tenant_id()
    if principal is None or not tenant_id:
        raise PermissionError("Native cancellation requires an authenticated actor and tenant")
    source = BackgroundCancellationSource(kind="background_job", task_id=target.task_id)
    scheduled: tuple[str, dict[str, Any]] | None = None
    async with tenant_write_scope(session) as write_session:
        job, metadata, slot = await _lock_owned_target(
            write_session, target, access=access, cancellation_authority=authority
        )
        execution_user_id = job.created_by_user_id
        if execution_user_id is None:
            raise ValueError("user_id must be a non-empty string without padding")
        execution_actor = parse_canonical_principal_id(execution_user_id)
        config = metadata["config"]
        conversation_id, child_call_id = config["conversation_id"], config["tool_call_id"]
        expected_stop_config = {
            "background_auth_mode": "internal_proxy",
            "conversation_id": conversation_id,
            "parent_call_id": child_call_id,
            "root_scope": None,
            "scope_source": source.model_dump(),
        }
        if "cancellation_job_id" in slot:
            stop_job_id = slot["cancellation_job_id"]
            if not isinstance(stop_job_id, str) or not stop_job_id or slot["state"] != "cancelled":
                raise ValueError("Invalid persisted native cancellation intent")
            # The source job lock serializes replacement of this backlink.
            # Never reset a terminal Stop or manufacture one for lost evidence.
            prior_stop = await write_session.scalar(
                sa.select(BatchJob)
                .where(
                    BatchJob.id == stop_job_id,
                    BatchJob.created_by_user_id == execution_user_id,
                    BatchJob.operation == SUBTREE_CANCELLATION_OPERATION,
                    BatchJob.job_metadata["config"] == expected_stop_config,
                )
                .with_for_update()
            )
            if prior_stop is not None and prior_stop.status in {"failed", "cancelled"}:
                stop_job_id, payload = await enqueue_subtree_cancellation_job_in_session(
                    write_session,
                    tenant_id=tenant_id,
                    user_id=execution_user_id,
                    conversation_id=conversation_id,
                    parent_call_id=child_call_id,
                    scope_source=source,
                    retry_of_job_id=prior_stop.id,
                )
                slot = {**slot, "cancellation_job_id": stop_job_id}
                job.job_metadata = {**metadata, "config": {**config, "event_wait": slot}}
                scheduled = stop_job_id, payload
        else:
            slot = {
                **slot,
                "state": "cancelled",
                "cancellation_requested_by": principal.user_id,
                "cancellation_authority": authority,
                "cancellation_requested_at": datetime.now(timezone.utc).isoformat(),
                "cancellation_scope_partition_key": current_runtime_scope_partition(),
            }
            job.job_metadata = {**metadata, "config": {**config, "event_wait": slot}}
            await write_session.flush()
            _cancelled, cascade = await _mark_cancelled_with_cascade_in_session(
                write_session, job.id, "Stopped by native event owner"
            )
            if cascade is None:
                stop_job_id, payload = await enqueue_subtree_cancellation_job_in_session(
                    write_session,
                    tenant_id=tenant_id,
                    user_id=execution_user_id,
                    conversation_id=conversation_id,
                    parent_call_id=child_call_id,
                    scope_source=source,
                )
            else:
                stop_job_id, payload, _tenant, _owner = cascade
                # Reuse the canonical job cancellation's own cascade, rather
                # than creating another Stop for the same request. It is not
                # visible until this transaction commits the source backlink.
                updated = await write_session.execute(
                    sa.text("""
                        UPDATE batch_jobs SET metadata = jsonb_set(
                            metadata, '{config,scope_source}', CAST(:scope_source AS jsonb)
                        ) WHERE id = :stop_job_id
                    """),
                    {"stop_job_id": stop_job_id, "scope_source": json.dumps(source.model_dump())},
                )
                if cast(CursorResult[Any], updated).rowcount != 1:  # stub: AsyncSession.execute drops CursorResult
                    raise ValueError("Native cancellation lost its canonical subtree Stop")
                payload = {**payload, "scope_source": source.model_dump()}
            slot = {**slot, "cancellation_job_id": stop_job_id}
            job.job_metadata = {**metadata, "config": {**config, "event_wait": slot}}
            scheduled = stop_job_id, payload

    logger.info(
        "Native delegation cancellation requested",
        event="delegation_event.cancellation_requested",
        data={
            "task_id": target.task_id,
            "actor_user_id": principal.user_id,
            "execution_user_id": execution_user_id,
            "authority": authority,
            "tenant_id": tenant_id,
            "scope_partition_key": current_runtime_scope_partition(),
        },
    )
    status: Literal["STOPPING", "STOPPED", "UNKNOWN"] = "UNKNOWN"
    if session is None:
        # Suppression and its retained Stop were committed before any network I/O.
        if scheduled is not None:
            schedule_subtree_cancellation(*scheduled, tenant_id=tenant_id, user_id=execution_user_id)
        status = await _proven_delegation_stop_status(
            target,
            tenant_id=tenant_id,
            execution_user_id=cast(str, execution_user_id),
            stop_job_id=stop_job_id,
            expected_stop_config=expected_stop_config,
        )
    return DelegationCancellationReceipt(
        **target.model_dump(),
        tenant_id=tenant_id,
        scope_partition_key=current_runtime_scope_partition(),
        actor=principal.identity,
        execution_actor=execution_actor,
        authority=authority,
        status=status,
        confirmed=status == "STOPPED",
    )
