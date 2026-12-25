"""Processing claim ownership and transaction locks."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
import contextvars
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from uuid import UUID

import sqlalchemy as sa


@dataclass(frozen=True)
class BatchJobOwnership:
    """Authority for exactly one local processing attempt."""

    job_id: str
    token: UUID
    generation: int
    owner_id: str
    lease_expires_at: datetime
    # Hints projected by the claim UPDATE, never authority: native resume
    # re-locks and validates the current slot and exact claim before writing.
    has_native_event_wait: bool = False
    native_event_binding_id: str | None = None
    admitted_runtime_identity: dict[str, Any] | None = field(default=None, compare=False, repr=False)
    # Shared only by this attempt's executor/tool tasks. It is an I/O hint;
    # every checkpoint write still revalidates the actual PG claim and slot.
    native_wait_registered: asyncio.Event = field(default_factory=asyncio.Event, compare=False, repr=False)
    approval_wait_id: str | None = None
    approval_wait_call_id: str | None = None
    operation: str | None = None
    tool_call_id: str | None = None
    tool_replay_policy: str | None = None
    failed_attempts: int = 0
    monotonic_deadline: float = field(default=0.0, compare=False, repr=False)


_current_job_claim: contextvars.ContextVar[BatchJobOwnership | None] = contextvars.ContextVar(
    "batch_job_claim", default=None
)


def current_job_claim() -> BatchJobOwnership | None:
    """The processing claim of the background job whose runner the current task executes."""
    return _current_job_claim.get()


@contextmanager
def job_claim_scope(ownership: BatchJobOwnership | None) -> Iterator[None]:
    """Bind generated-output authority; independently fenced input uses no issuer."""
    token = _current_job_claim.set(ownership)
    try:
        yield
    finally:
        _current_job_claim.reset(token)


class BatchJobClaimLost(RuntimeError):
    """Raised before a stale worker can mutate job or item state."""


def _ownership_params(ownership: BatchJobOwnership) -> dict[str, Any]:
    if not isinstance(ownership, BatchJobOwnership):
        raise TypeError("A BatchJobOwnership returned by mark_processing is required")
    return {"job_id": ownership.job_id, "claim_token": ownership.token}


async def lock_processing_claim_in_session(session: Any, ownership: BatchJobOwnership) -> None:
    """Fence caller-owned mutations and serialize them with cancellation or claim takeover."""
    owned = await session.execute(
        sa.text(
            "SELECT id FROM batch_jobs WHERE id = :job_id AND status = 'processing' "
            "AND claim_token = :claim_token AND claim_generation = :claim_generation "
            "AND claim_owner_id = :claim_owner_id AND lease_expires_at > clock_timestamp() FOR UPDATE"
        ),
        {
            **_ownership_params(ownership),
            "claim_generation": ownership.generation,
            "claim_owner_id": ownership.owner_id,
        },
    )
    if owned.first() is None:
        raise BatchJobClaimLost(
            f"Batch job {ownership.job_id!r} no longer belongs to claim generation {ownership.generation}"
        )
