"""Read approval dispatch wait state without starting a dispatch."""

from typing import TYPE_CHECKING

import sqlalchemy as sa

from agentflow_core.database.approval_dispatch_queries import foreground_dispatch_run_query
from agentflow_core.database.connection import tenant_session_scope
from agentflow_core.database.job_control.job_claim import BatchJobOwnership
from agentflow_core.database.migration_models import (
    ApprovalDispatchWait,
    BatchJob,
)
from agentflow_core.models.approval_models import ApprovalRequest

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession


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
