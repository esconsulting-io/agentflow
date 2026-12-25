"""Root-turn authority: the lease identity, its current owner, and the per-transaction fence.

Leaf module shared by the root-turn coordinator and the response-write fences, so neither has to import
the other at call time.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field as dataclass_field
import time
from typing import Any
import uuid

from asyncpg import PostgresError
import sqlalchemy as sa
from sqlalchemy.exc import DBAPIError, IntegrityError, TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.bounded_transaction import TimeoutProfile, statement_lock_wait
from agentflow_core.database.connection import get_database, resolved_tenant_name
from agentflow_core.execution_contract import RootTurnAuthorityLost


class JobClaimStopped(RootTurnAuthorityLost):
    """A cancellation, such as a Stop, ended the producer's job claim: the turn was stopped, not lost."""


def stopped_by_claim_cancellation(exc: BaseException | None) -> bool:
    """Whether ``exc`` or an exception it was raised from is a ``JobClaimStopped``."""
    seen: set[int] = set()
    while exc is not None and id(exc) not in seen:
        if isinstance(exc, JobClaimStopped):
            return True
        seen.add(id(exc))
        exc = exc.__cause__ or exc.__context__
    return False


class RootTurnAuthorityUnavailable(RuntimeError):
    """Database authority could not be established or its transaction terminated."""


@dataclass(frozen=True)
class RootTurnAuthority:
    conversation_id: str
    owner_id: uuid.UUID
    generation: int
    attempt_id: str
    tenant_name: str

    def __post_init__(self) -> None:
        for field in (self.conversation_id, self.attempt_id, self.tenant_name):
            require_root_turn_identity(field)
        if not isinstance(self.owner_id, uuid.UUID) or type(self.generation) is not int or self.generation < 1:
            raise ValueError("RootTurnAuthority requires a UUID owner and positive integer generation")


def require_root_turn_identity(value: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 255:
        raise ValueError("Root-turn identity must be a nonempty string of at most 255 characters")


def require_root_turn_authority(authority: RootTurnAuthority) -> None:

    if not isinstance(authority, RootTurnAuthority):
        raise TypeError("RootTurnAuthority is required")
    if authority.tenant_name != resolved_tenant_name():
        raise ValueError("RootTurnAuthority belongs to a different tenant")


@contextmanager
def root_turn_authority_errors() -> Iterator[None]:
    try:
        yield
    except IntegrityError:
        raise
    except (DBAPIError, SQLAlchemyTimeoutError, PostgresError, OSError) as exc:
        raise RootTurnAuthorityUnavailable("Root-turn database authority is unavailable") from exc


# One statement bounds the lock wait, takes a shared row lock, evaluates expiry
# after any wait, and restores the caller's lock wait. FOR SHARE blocks
# takeover, renewal and release until the caller commits without serializing
# the owner's own concurrent writers.
_FENCE_BOUND = statement_lock_wait(TimeoutProfile.ROOT_TURN_FENCE)
_LEASES = sa.table(
    "conversation_root_turn_leases",
    sa.column("conversation_id"),
    sa.column("owner_id"),
    sa.column("generation"),
    sa.column("attempt_id"),
    sa.column("expires_at"),
)
_FENCE_LEASE = (
    sa.select(_LEASES.c.owner_id, _LEASES.c.generation, _LEASES.c.attempt_id, _LEASES.c.expires_at)
    .where(_LEASES.c.conversation_id == sa.bindparam("conversation_id"), _FENCE_BOUND.applied.is_not(None))
    .with_for_update(read=True)
    .lateral("lease")
)
_FENCE_SQL = sa.select(
    sa.and_(
        _FENCE_LEASE.c.owner_id == sa.bindparam("owner_id"),
        _FENCE_LEASE.c.generation == sa.bindparam("generation"),
        _FENCE_LEASE.c.attempt_id == sa.bindparam("attempt_id"),
        _FENCE_LEASE.c.expires_at > sa.func.clock_timestamp(),
    ).label("valid"),
    _FENCE_BOUND.restore.label("restored"),
).select_from(_FENCE_BOUND.source.outerjoin(_FENCE_LEASE, sa.true()))


@dataclass
class RootTurnLease:
    """One renewable owner, shared by the tasks executing its root turn.

    Tasks spawned under ``bind_root_turn`` inherit the lease. Released copies
    cannot dispatch new generated work. Only previously committed intents may
    replay under their sealed issuer; independent server work explicitly detaches.
    """

    authority: RootTurnAuthority
    valid_until: float
    lost: BaseException | None = None
    released: bool = False
    owner_task: asyncio.Task | None = None
    # Receipts still awaiting a successful root run, and those this turn's input history included.
    unconsumed_receipt_seqs: set[int] = dataclass_field(default_factory=set)
    input_receipt_seqs: set[int] = dataclass_field(default_factory=set)
    run_id: str | None = None
    root_call_id: str | None = None
    response_root_call_ids: tuple[str, ...] = ()
    response_outcomes: dict[str, tuple[str, dict[str, Any] | None]] = dataclass_field(default_factory=dict)
    response_stream_finished: bool = False
    preserved_for_recovery: bool = False
    # Committed conversation saves of this turn whose background apply is still running.
    applying_saves: set[asyncio.Task[None]] = dataclass_field(default_factory=set)

    def track_save(self, task: asyncio.Task[None]) -> None:
        self.applying_saves.add(task)
        task.add_done_callback(self.applying_saves.discard)

    async def finish_saves(self) -> None:
        """Wait for the saves already being applied, without cancelling them when the waiter is cancelled."""
        if self.applying_saves:
            await asyncio.wait(self.applying_saves)

    def check(self) -> None:
        if self.preserved_for_recovery:
            raise RootTurnAuthorityLost("Interrupted root was retained for its recovery successor")
        if self.released:
            raise RootTurnAuthorityLost("Root-turn producer has already released its owner")
        if self.lost is not None:
            raise RootTurnAuthorityLost("Root-turn authority was lost") from self.lost
        if time.monotonic() >= self.valid_until:
            error = RootTurnAuthorityLost("Root-turn authority could not be verified before expiry")
            self.revoke(error)
            raise error

    def revoke(self, error: BaseException) -> None:
        if self.lost is not None or self.released:
            return
        self.lost = error
        if self.owner_task is not None and self.owner_task is not asyncio.current_task() and not self.owner_task.done():
            self.owner_task.cancel()


_current_root_turn: ContextVar[RootTurnLease | None] = ContextVar("current_root_turn_authority", default=None)


def current_root_turn() -> RootTurnLease | None:
    lease = _current_root_turn.get()
    if lease is None or lease.released:
        return None
    return lease


def check_current_root_turn() -> None:
    lease = _current_root_turn.get()
    if lease is not None:
        lease.check()


_recording_own_cancellation: ContextVar[bool] = ContextVar("recording_own_cancellation", default=False)


@contextmanager
def recording_own_cancellation() -> Iterator[None]:
    """Let a producer whose job claim a Stop cancelled still record its own cancellation.

    A Stop cancels a processing job and clears its claim token in the Stop's own transaction, so nothing the
    producer writes afterwards lands. Its cancellation bookkeeping must still land: the partial segment it was
    streaming settles as ``cancelled_partial`` and its run settles as ``cancelled``. Only those writes enter this
    scope; inside it, a claim that a cancellation ended, with its generation and owner retained, stays current.
    """
    token = _recording_own_cancellation.set(True)
    try:
        yield
    finally:
        _recording_own_cancellation.reset(token)


def is_recording_own_cancellation() -> bool:
    return _recording_own_cancellation.get()


async def fence_root_turn_transaction(session: AsyncSession, authority: RootTurnAuthority) -> None:
    """Validate and retain the exact authority fence until the caller commits."""

    require_root_turn_authority(authority)
    db = await get_database()
    if session.bind is not db.engine:
        raise ValueError("Root-turn guard requires the canonical tenant session")
    with root_turn_authority_errors():
        valid = await session.scalar(
            _FENCE_SQL,
            {
                "conversation_id": authority.conversation_id,
                "owner_id": authority.owner_id,
                "generation": authority.generation,
                "attempt_id": authority.attempt_id,
                **_FENCE_BOUND.params,
            },
        )
    if not valid:
        raise RootTurnAuthorityLost("Root-turn lease was expired or replaced")
