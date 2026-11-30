"""Opt-in durable approval gates before a background executable has started."""

from dataclasses import dataclass
from datetime import datetime, timezone
import json
from typing import Any, Literal, cast

import sqlalchemy as sa

from config import settings
from framework.artifacts.json_contract import json_values_equal
from framework.batch.job_store import BatchJobOwnership, current_job_claim, lock_processing_claim_in_session
from framework.database.connection import get_async_session
from framework.database.migration_models import (
    ApprovalDispatchWait,
    ArtifactInstance,
    BatchJob,
    ConversationRun,
    ForegroundApprovalCheckpoint,
)
from framework.models.approval_models import ApprovalConfig, ApprovalRequest, ApprovalResponse, ApprovalStatus
from framework.models.executable import ExecutionContext
from framework.services.artifact_service import ArtifactService


@dataclass(frozen=True)
class DurableDispatchApproval:
    request: ApprovalRequest
    response: ApprovalResponse | None
    job_id: str
    protocol: Literal["background_v1", "foreground_v1"] = "background_v1"


def _request_payload(request: ApprovalRequest) -> dict[str, Any]:
    payload = request.model_dump(mode="json")
    payload["dispatch_wait_job_id"] = request.dispatch_wait_job_id
    if request.server_evidence is not None:
        payload["server_evidence"] = request.server_evidence.model_dump(mode="json")
    return payload


async def ensure_dispatch_approval_card(
    request: ApprovalRequest,
) -> tuple[ApprovalRequest, ApprovalResponse | None]:
    # The durable intent precedes the card. A crash between them reconstructs
    # the same card and ID from this server-owned request, never a new approval.
    persisted = await ArtifactService.get_approval_request(request.id)
    if persisted is None:
        if await ArtifactService.create_approval_artifact(request) is None:
            raise RuntimeError("Durable approval card could not be persisted")
        persisted = request
    expected = _request_payload(request)
    actual = _request_payload(persisted)
    actual["status"] = ApprovalStatus.PENDING.value
    if not json_values_equal(expected, actual):
        raise PermissionError("Durable approval card does not match its admitted request")
    response = await ArtifactService.get_approval_response(request.id)
    if response is None and persisted.is_expired():
        from framework.services.approval_manager import get_approval_manager

        response = await get_approval_manager()._resolve_request(
            persisted,
            ApprovalResponse(
                request_id=persisted.id,
                status=ApprovalStatus.TIMEOUT,
                approver="system",
                reason=f"Request timed out after {persisted.timeout_seconds} seconds",
            ),
        )
    return persisted, response


async def approval_policy_for_dispatch(job_id: str, approval_id: str, call_id: str) -> ApprovalConfig:
    """A saved gate cannot be waived by changing its live definition while it waits."""
    async with get_async_session() as session:
        wait = await session.scalar(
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
    request: ApprovalRequest, *, context: ExecutionContext, escalate_on_timeout: bool
) -> DurableDispatchApproval | None:
    """Bind only a top-level pre-execution gate to the current real processing claim.

    A nested agent tool gate cannot restart its paid parent without a native
    transcript continuation. It therefore retains the existing live workflow.
    """
    claim = current_job_claim()
    if claim is None:
        if escalate_on_timeout or not settings.AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED:
            return None
        from framework.services.foreground_approvals import prepare_foreground_approval

        return await prepare_foreground_approval(request, context=context)
    if claim.operation in {"foreground_approval", "foreground_continuation"} and not escalate_on_timeout:
        from framework.services.foreground_approvals import prepare_foreground_approval

        successor = await prepare_foreground_approval(request, context=context)
        if successor is not None:
            return successor
    if not settings.AGENTFLOW_DURABLE_BACKGROUND_APPROVALS_ENABLED and not claim.approval_wait_id:
        return None
    if request.conversation_id is None or escalate_on_timeout:
        if claim.approval_wait_id:
            raise PermissionError("Durable approval policy changed before resume")
        return None
    async with get_async_session() as session:
        await lock_processing_claim_in_session(session, claim)
        job = await session.get(BatchJob, claim.job_id)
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
        wait = await session.get(ApprovalDispatchWait, claim.job_id)
        if metadata["operation"] == "foreground_approval":
            from framework.database.migration_models import ForegroundApprovalCheckpoint
            from framework.services.conversation_root_turn_service import current_root_turn

            checkpoint = await session.get(ForegroundApprovalCheckpoint, claim.job_id)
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
                request=_request_payload(request),
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
            )
            session.add(wait)
            await session.execute(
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
        await session.commit()
    persisted, response = await ensure_dispatch_approval_card(request)
    if response is not None:
        async with get_async_session() as session:
            await lock_processing_claim_in_session(session, claim)
            await session.execute(
                sa.update(ApprovalDispatchWait)
                .where(ApprovalDispatchWait.job_id == claim.job_id, ApprovalDispatchWait.approval_id == persisted.id)
                .values(parked_at=None)
            )
            await session.commit()
    return DurableDispatchApproval(
        persisted,
        response,
        claim.job_id,
        protocol="foreground_v1" if metadata["operation"] == "foreground_approval" else "background_v1",
    )


def foreground_dispatch_run_query(job_id):
    """The original recipient and root must still own an open foreground run."""
    from framework.services.foreground_approvals import foreground_successor_query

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


async def dispatch_wait_is_active(request: ApprovalRequest, *, claim: BatchJobOwnership | None = None) -> bool:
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
    async with get_async_session() as session:
        return bool(await session.scalar(sa.select(predicate)))


async def active_dispatch_wait_ids(requests: list[ApprovalRequest]) -> set[str]:
    """Check a bounded cleanup batch without probing one job per approval."""
    pairs = [(request.id, request.dispatch_wait_job_id) for request in requests]
    if not pairs:
        return set()
    async with get_async_session() as session:
        result = await session.scalars(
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


async def queue_resolved_dispatch_waits(*, approval_id: str | None = None) -> int:
    """Recover a decision/queue crash gap in one bounded, locked database operation."""
    async with get_async_session() as session:
        ready = (
            sa.select(BatchJob.id)
            .join(ApprovalDispatchWait, ApprovalDispatchWait.job_id == BatchJob.id)
            .join(ArtifactInstance, ArtifactInstance.id == ApprovalDispatchWait.approval_id)
            .where(
                BatchJob.status == "queued",
                ApprovalDispatchWait.parked_at.is_not(None),
                BatchJob.job_metadata["config"]["approval_wait_id"].astext == ApprovalDispatchWait.approval_id,
                ArtifactInstance.artifact_type == "approval_request",
                ArtifactInstance.state["status"].astext.in_(
                    tuple(status.value for status in ApprovalStatus if status != ApprovalStatus.PENDING)
                ),
                sa.or_(BatchJob.run_after.is_(None), BatchJob.run_after > sa.func.now()),
            )
            .order_by(ApprovalDispatchWait.parked_at, BatchJob.id)
            .limit(100)
            .with_for_update(of=BatchJob, skip_locked=True)
        )
        if approval_id is not None:
            ready = ready.where(ApprovalDispatchWait.approval_id == approval_id)
        ids = ready.cte("ready_approval_dispatches")
        result = await session.execute(
            sa.update(BatchJob)
            .where(BatchJob.id.in_(sa.select(ids.c.id)))
            .values(run_after=sa.func.now())
            .returning(BatchJob.id)
        )
        await session.commit()
        return len(result.scalars().all())


async def queue_drained_approval_wait(claim: BatchJobOwnership) -> None:
    """Release a parked approval's exact claim only after producer and heartbeat stop."""
    from framework.services.response_write_fences import seal_job_writer_in_session

    async with get_async_session() as session:
        await lock_processing_claim_in_session(session, claim)
        job = await session.get(BatchJob, claim.job_id)
        wait = await session.get(ApprovalDispatchWait, claim.job_id)
        if job is None or wait is None:
            raise PermissionError("Only a recorded approval gate can park this dispatch")
        metadata = cast(dict[str, Any], job.job_metadata)
        if metadata["config"].get("approval_wait_id") != cast(str, wait.approval_id):
            raise PermissionError("Only a recorded approval gate can park this dispatch")
        request = ApprovalRequest.model_validate_json(json.dumps(wait.request))
        await seal_job_writer_in_session(session, claim, outcome="parked")
        wait.parked_at = datetime.now(timezone.utc)
        await session.execute(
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
        await session.commit()
    await queue_resolved_dispatch_waits(approval_id=request.id)
