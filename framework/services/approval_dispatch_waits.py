"""Opt-in durable approval gates before a background executable has started."""

from datetime import datetime, timezone
import json
from typing import TYPE_CHECKING, Any, cast

import sqlalchemy as sa

from config.settings import settings
from framework.artifacts.json_contract import json_values_equal
from framework.batch.job_store import BatchJobOwnership, current_job_claim, lock_processing_claim_in_session
from framework.database.connection import tenant_session_scope, tenant_write_scope
from framework.database.migration_models import (
    ApprovalDispatchWait,
    BatchJob,
    ConversationRun,
    ForegroundApprovalCheckpoint,
)
from framework.execution.root_turn_authority import current_root_turn
from framework.models.approval_models import ApprovalConfig, ApprovalRequest
from framework.models.executable import ExecutionContext
from framework.services.approval_manager import (
    DurableDispatchApproval,
    dispatch_request_payload,
    ensure_dispatch_approval_card,
    queue_resolved_dispatch_waits,
)
from framework.services.foreground_approvals import foreground_successor_query, prepare_foreground_approval
from framework.services.response_write_fences import seal_job_writer_in_session

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


async def approval_policy_for_dispatch(
    job_id: str, approval_id: str, call_id: str, *, session: "AsyncSession | None" = None
) -> ApprovalConfig:
    """A saved gate cannot be waived by changing its live definition while it waits."""
    async with tenant_session_scope(session) as read_session:
        wait = await read_session.scalar(
            sa.select(ApprovalDispatchWait).where(
                ApprovalDispatchWait.job_id == job_id, ApprovalDispatchWait.approval_id == approval_id
            )
        )
        if wait is None:
            raise PermissionError("Durable approval resume record is missing")
        request = ApprovalRequest.model_validate_json(json.dumps(wait.request))
        if request.call_id != call_id or request.dispatch_wait_job_id != job_id:
            raise PermissionError("Durable approval policy belongs to another dispatch")
        return ApprovalConfig(enabled=True, timeout_seconds=request.timeout_seconds, policy_overridable=False)


async def prepare_dispatch_approval(
    request: ApprovalRequest,
    *,
    context: ExecutionContext,
    escalate_on_timeout: bool,
    session: "AsyncSession | None" = None,
) -> DurableDispatchApproval | None:
    """Bind only a top-level pre-execution gate to the current real processing claim.

    A nested agent tool gate cannot restart its paid parent without a native
    transcript continuation. It therefore retains the existing live workflow.

    The wait record commits before its approval card is exposed, and the card's
    resolution un-parks it in a second transaction. A caller that passes ``session``
    joins its open transaction for both writes and must commit before anyone acts on
    the returned card.
    """
    claim = current_job_claim()
    if claim is None:
        if escalate_on_timeout or not settings.AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED:
            return None

        return await prepare_foreground_approval(request, context=context, session=session)
    if claim.operation in {"foreground_approval", "foreground_continuation"} and not escalate_on_timeout:
        successor = await prepare_foreground_approval(request, context=context, session=session)
        if successor is not None:
            return successor
    if not settings.AGENTFLOW_DURABLE_BACKGROUND_APPROVALS_ENABLED and not claim.approval_wait_id:
        return None
    if request.conversation_id is None or escalate_on_timeout:
        if claim.approval_wait_id:
            raise PermissionError("Durable approval policy changed before resume")
        return None
    async with tenant_write_scope(session) as write_session:
        await lock_processing_claim_in_session(write_session, claim)
        job = await write_session.get(BatchJob, claim.job_id)
        if job is None:
            raise PermissionError("Durable approval dispatch no longer exists")
        metadata = cast(dict[str, Any], job.job_metadata)
        config = metadata["config"]
        if type(metadata) is not dict or type(config) is not dict:
            raise ValueError("Durable approval dispatch metadata must be JSON objects")
        if (
            metadata["operation"] not in {"tool_async", "sub_agent_async", "foreground_approval"}
            or config["tool_call_id"] != request.call_id
        ):
            if claim.approval_wait_id:
                raise PermissionError("Durable approval resume does not match its dispatch")
            return None
        if (
            config["conversation_id"] != request.conversation_id
            or cast(str, job.created_by_user_id) != request.user_id
            or config["parent_call_id"] != context.parent_call_id
            or config["root_call_id"] != context.root_call_id
        ):
            raise PermissionError("Durable approval requires the exact admitted dispatch identity")
        wait = await write_session.get(ApprovalDispatchWait, claim.job_id)
        if metadata["operation"] == "foreground_approval":
            checkpoint = await write_session.get(ForegroundApprovalCheckpoint, claim.job_id)
            lease = current_root_turn()
            if (
                wait is None
                or wait.protocol != "foreground_v1"
                or checkpoint is None
                or checkpoint.started_at is None
                or lease is None
                or lease.run_id != checkpoint.run_id
            ):
                raise PermissionError("Foreground approval has no admitted root successor")
        if wait is None:
            if claim.approval_wait_id:
                raise PermissionError("Durable approval resume record is missing")
            request.dispatch_wait_job_id = claim.job_id
            wait = ApprovalDispatchWait(
                job_id=claim.job_id,
                approval_id=request.id,
                request=dispatch_request_payload(request),
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
            )
            write_session.add(wait)
            await write_session.execute(
                sa.update(BatchJob)
                .where(BatchJob.id == claim.job_id)
                .values(job_metadata={**metadata, "config": {**config, "approval_wait_id": request.id}})
            )
        else:
            retained_request = dict(wait.request)
            # Older parked jobs use the edit rule resolved by the same tool on resume.
            retained_request.setdefault("arguments_editable", request.arguments_editable)
            original = ApprovalRequest.model_validate_json(json.dumps(retained_request))
            if (
                original.id != cast(str, wait.approval_id)
                or original.dispatch_wait_job_id != claim.job_id
                or original.call_id != request.call_id
                or original.conversation_id != request.conversation_id
                or original.user_id != request.user_id
                or original.arguments_editable != request.arguments_editable
                or original.tool_name != request.tool_name
                or cast(str | None, wait.parent_call_id) != context.parent_call_id
                or cast(str | None, wait.root_call_id) != context.root_call_id
                or config.get("approval_wait_id") != original.id
                or not json_values_equal(original.arguments, request.arguments)
                or not json_values_equal(
                    original.server_evidence.model_dump(mode="json") if original.server_evidence else None,
                    request.server_evidence.model_dump(mode="json") if request.server_evidence else None,
                )
            ):
                raise PermissionError("Durable approval preview or dispatch identity changed before resume")
            request = original
    persisted, response = await ensure_dispatch_approval_card(request)
    if response is not None:
        async with tenant_write_scope(session) as write_session:
            await lock_processing_claim_in_session(write_session, claim)
            await write_session.execute(
                sa.update(ApprovalDispatchWait)
                .where(ApprovalDispatchWait.job_id == claim.job_id, ApprovalDispatchWait.approval_id == persisted.id)
                .values(parked_at=None)
            )
    return DurableDispatchApproval(
        persisted,
        response,
        claim.job_id,
        protocol="foreground_v1" if metadata["operation"] == "foreground_approval" else "background_v1",
    )


def foreground_dispatch_run_query(job_id):
    """The original recipient and root must still own an open foreground run."""
    return (
        sa.select(ConversationRun.id)
        .join(ForegroundApprovalCheckpoint, ForegroundApprovalCheckpoint.run_id == ConversationRun.id)
        .join(ApprovalDispatchWait, ApprovalDispatchWait.job_id == ForegroundApprovalCheckpoint.job_id)
        .join(BatchJob, BatchJob.id == ApprovalDispatchWait.job_id)
        .where(
            ForegroundApprovalCheckpoint.job_id == job_id,
            ~sa.exists(foreground_successor_query(ForegroundApprovalCheckpoint.job_id, ConversationRun.id)),
            ConversationRun.status.in_(("running", "waiting_for_user")),
            ConversationRun.conversation_id == BatchJob.job_metadata["config"]["conversation_id"].astext,
            ConversationRun.root_call_id == ApprovalDispatchWait.root_call_id,
            ConversationRun.user_id == BatchJob.created_by_user_id,
        )
    )


def _live_dispatch_protocol():
    return sa.or_(
        ApprovalDispatchWait.protocol == "background_v1",
        sa.exists(foreground_dispatch_run_query(ApprovalDispatchWait.job_id).correlate(ApprovalDispatchWait, BatchJob)),
    )


async def dispatch_wait_is_active(
    request: ApprovalRequest, *, claim: BatchJobOwnership | None = None, session: "AsyncSession | None" = None
) -> bool:
    """A protocol marker is not authority without its actual admitted job and record."""
    predicate = sa.exists().where(
        ApprovalDispatchWait.approval_id == request.id,
        ApprovalDispatchWait.job_id == request.dispatch_wait_job_id,
        BatchJob.id == ApprovalDispatchWait.job_id,
        BatchJob.status.in_(("queued", "processing")),
        _live_dispatch_protocol(),
        BatchJob.created_by_user_id == request.user_id,
        BatchJob.job_metadata["config"]["approval_wait_id"].astext == request.id,
        BatchJob.job_metadata["config"]["conversation_id"].astext == request.conversation_id,
        BatchJob.job_metadata["config"]["tool_call_id"].astext == request.call_id,
    )
    if claim is not None:
        predicate = predicate.where(
            BatchJob.id == claim.job_id,
            BatchJob.status == "processing",
            BatchJob.claim_token == claim.token,
            BatchJob.claim_generation == claim.generation,
            BatchJob.claim_owner_id == claim.owner_id,
            BatchJob.lease_expires_at > sa.func.clock_timestamp(),
        )
    async with tenant_session_scope(session) as read_session:
        return bool(await read_session.scalar(sa.select(predicate)))


async def active_dispatch_wait_ids(
    requests: list[ApprovalRequest], *, session: "AsyncSession | None" = None
) -> set[str]:
    """Check a bounded cleanup batch without probing one job per approval."""
    pairs = [(request.id, request.dispatch_wait_job_id) for request in requests]
    if not pairs:
        return set()
    async with tenant_session_scope(session) as read_session:
        result = await read_session.scalars(
            sa.select(ApprovalDispatchWait.approval_id)
            .join(BatchJob, BatchJob.id == ApprovalDispatchWait.job_id)
            .where(
                sa.tuple_(ApprovalDispatchWait.approval_id, ApprovalDispatchWait.job_id).in_(pairs),
                _live_dispatch_protocol(),
                BatchJob.status.in_(("queued", "processing")),
                BatchJob.job_metadata["config"]["approval_wait_id"].astext == ApprovalDispatchWait.approval_id,
            )
        )
        return set(result.all())


async def queue_drained_approval_wait(claim: BatchJobOwnership, *, session: "AsyncSession | None" = None) -> None:
    """Release a parked approval's exact claim only after producer and heartbeat stop.

    The release commits before an already resolved approval re-wakes the job in its own
    transaction. A caller that passes ``session`` joins its open transaction for both.
    """
    async with tenant_write_scope(session) as write_session:
        await lock_processing_claim_in_session(write_session, claim)
        job = await write_session.get(BatchJob, claim.job_id)
        wait = await write_session.get(ApprovalDispatchWait, claim.job_id)
        if job is None or wait is None:
            raise PermissionError("Only a recorded approval gate can park this dispatch")
        metadata = cast(dict[str, Any], job.job_metadata)
        if metadata["config"].get("approval_wait_id") != cast(str, wait.approval_id):
            raise PermissionError("Only a recorded approval gate can park this dispatch")
        request = ApprovalRequest.model_validate_json(json.dumps(wait.request))
        await seal_job_writer_in_session(write_session, claim, outcome="parked")
        wait.parked_at = datetime.now(timezone.utc)
        await write_session.execute(
            sa.update(BatchJob)
            .where(BatchJob.id == claim.job_id)
            .values(
                status="queued",
                run_after=request.expires_at or datetime.max.replace(tzinfo=timezone.utc),
                started_at=None,
                completed_at=None,
                error=None,
                claim_token=None,
                claim_started_at=None,
                claim_owner_id=None,
                lease_expires_at=None,
                heartbeat_at=None,
            )
        )
    await queue_resolved_dispatch_waits(approval_id=request.id, session=session)
