"""Fence a producer's writes to its exact batch-job claim, telling a stopped claim from a lost one."""

from typing import Any

from framework.execution.root_turn_authority import (
    JobClaimStopped,
    RootTurnAuthorityLost,
    is_recording_own_cancellation,
)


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
