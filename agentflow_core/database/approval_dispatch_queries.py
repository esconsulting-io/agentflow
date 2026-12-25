"""Run ownership and successor queries shared by approval dispatch and artifact updates."""

from typing import Any

import sqlalchemy as sa

from agentflow_core.database.migration_models import (
    ApprovalDispatchWait,
    BatchJob,
    ConversationRun,
    ForegroundApprovalCheckpoint,
)


def foreground_successor_query(job_id: Any, run_id: Any) -> sa.Select:
    """Positive handoff evidence; a merely prepared later card is not a drained successor."""
    successor = ForegroundApprovalCheckpoint.__table__.alias("foreground_successor")
    return (
        sa.select(successor.c.job_id)
        .where(
            successor.c.predecessor_job_id == job_id,
            successor.c.run_id == run_id,
            successor.c.parked_at.is_not(None),
        )
        .correlate_except(successor)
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
