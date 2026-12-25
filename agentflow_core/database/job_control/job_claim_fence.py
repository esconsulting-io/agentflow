"""Fence a producer's writes to its exact batch-job claim, telling a stopped claim from a lost one."""

from typing import Any

import sqlalchemy as sa

from agentflow_core.database.job_control.root_turn_authority import JobClaimStopped, is_recording_own_cancellation
from agentflow_core.execution_contract import RootTurnAuthorityLost


def _claim_stopped(row: Any, claim: Any) -> bool:
    """A cancellation, such as a Stop, ended this exact claim; every cancel path keeps its generation and owner."""
    return (
        row["status"] == "cancelled"
        and row["abandonment_reason"] == "cancelled"
        and row["claim_token"] is None
        and row["claim_generation"] == claim.generation
        and row["claim_owner_id"] == claim.owner_id
    )


def require_claim_row(row: Any, claim: Any, message: str) -> None:
    """Fence a locked ``batch_jobs`` row (with ``live`` and ``abandonment_reason``) to ``claim``.

    A claim a Stop ended raises ``JobClaimStopped``, except inside ``recording_own_cancellation``, where the
    producer records its own cancellation; any other mismatch raises ``RootTurnAuthorityLost``.
    """
    if (
        row["status"] == "processing"
        and row["claim_token"] == claim.token
        and row["claim_generation"] == claim.generation
        and row["claim_owner_id"] == claim.owner_id
        and row["live"] is True
    ):
        return
    if _claim_stopped(row, claim):
        if is_recording_own_cancellation():
            return
        raise JobClaimStopped(message)
    raise RootTurnAuthorityLost(message)


async def lock_job_claim_row(session: Any, job_id: str) -> Any:
    row = (
        (
            await session.execute(
                sa.text("""
        SELECT id, created_by_user_id, status, claim_token, claim_generation, claim_owner_id,
               lease_expires_at, metadata, abandonment_reason,
               lease_expires_at > clock_timestamp() AS live
        FROM batch_jobs WHERE id=:job_id FOR UPDATE
    """),
                {"job_id": job_id},
            )
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        raise RootTurnAuthorityLost("Claimed conversation writer is unavailable")
    return row


async def fence_active_job_claim_in_session(session: Any, ownership: Any) -> None:
    row = await lock_job_claim_row(session, ownership.job_id)
    require_claim_row(row, ownership, "The actual producer claim is expired or replaced")
