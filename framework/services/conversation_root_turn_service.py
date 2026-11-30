"""PostgreSQL root-turn authority. Transactions here must contain database work only.

One renewable owner per conversation runs root turns. Acquisition, renewal and
release own short transactions; protected writers fence their own transaction
against the bound owner, so an expired or replaced owner can never write.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field as dataclass_field
from datetime import timedelta
import time
from typing import Any
import uuid

from asyncpg import PostgresError
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.exc import DBAPIError, IntegrityError, TimeoutError as SQLAlchemyTimeoutError
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_async_session, get_database, resolved_tenant_name
from framework.database.migration_models import ConversationRootTurnLease
from framework.services.child_notice_receipts import unconsumed_receipt_seqs

ROOT_TURN_LEASE_SECONDS = 60
ROOT_TURN_RENEWAL_SECONDS = 20
_FENCE_LOCK_TIMEOUT = "5s"
_LEASE = ConversationRootTurnLease.__table__


class RootTurnAuthorityLost(RuntimeError):
    """The supplied owner no longer has authority for this root turn."""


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
            _require_identity(field)
        if not isinstance(self.owner_id, uuid.UUID) or type(self.generation) is not int or self.generation < 1:
            raise ValueError("RootTurnAuthority requires a UUID owner and positive integer generation")


@dataclass(frozen=True)
class RootTurnGrant:
    """A successful acquisition; ``replaced_expired_owner`` means the previous owner died holding the turn.

    ``unconsumed_receipt_seqs`` is read in the acquiring transaction; only the owner changes it afterwards.
    """

    authority: RootTurnAuthority
    replaced_expired_owner: bool
    unconsumed_receipt_seqs: frozenset[int]
    run_id: str | None = None
    root_call_id: str | None = None


def _require_identity(value: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 255:
        raise ValueError("Root-turn identity must be a nonempty string of at most 255 characters")


def _require_authority(authority: RootTurnAuthority) -> None:
    if not isinstance(authority, RootTurnAuthority):
        raise TypeError("RootTurnAuthority is required")
    if authority.tenant_name != resolved_tenant_name():
        raise ValueError("RootTurnAuthority belongs to a different tenant")


def _matches(authority: RootTurnAuthority):
    return sa.and_(
        _LEASE.c.conversation_id == authority.conversation_id,
        _LEASE.c.owner_id == authority.owner_id,
        _LEASE.c.generation == authority.generation,
        _LEASE.c.attempt_id == authority.attempt_id,
    )


@contextmanager
def _authority_errors() -> Iterator[None]:
    try:
        yield
    except IntegrityError:
        raise
    except (DBAPIError, SQLAlchemyTimeoutError, PostgresError, OSError) as exc:
        raise RootTurnAuthorityUnavailable("Root-turn database authority is unavailable") from exc


async def _bound_transaction(session: AsyncSession) -> None:
    """Bound a transaction this module owns end to end."""
    await session.execute(
        sa.text(
            "SELECT set_config('lock_timeout', '5s', true), "
            "set_config('statement_timeout', '10s', true), "
            "set_config('idle_in_transaction_session_timeout', '10s', true)"
        )
    )


# One statement bounds the lock wait, takes a shared row lock, evaluates expiry
# after any wait, and restores the caller's lock_timeout. FOR SHARE blocks
# takeover, renewal and release until the caller commits without serializing
# the owner's own concurrent writers.
_FENCE_SQL = sa.text(
    """
    SELECT
        lease.owner_id = :owner_id
            AND lease.generation = :generation
            AND lease.attempt_id = :attempt_id
            AND lease.expires_at > clock_timestamp() AS valid,
        set_config('lock_timeout', bounded.previous, true) AS restored
    FROM (
        SELECT current_setting('lock_timeout') AS previous,
               set_config('lock_timeout', :lock_timeout, true) AS applied
    ) bounded
    LEFT JOIN LATERAL (
        SELECT owner_id, generation, attempt_id, expires_at
        FROM conversation_root_turn_leases
        WHERE conversation_id = :conversation_id AND bounded.applied IS NOT NULL
        FOR SHARE
    ) lease ON true
    """
)


async def acquire_root_turn(
    conversation_id: str,
    attempt_id: str,
    *,
    run_id: str | None = None,
    approval_resume_job_id: str | None = None,
    continuation_job_id: str | None = None,
) -> RootTurnGrant | None:
    """Acquire once; return None when an unexpired owner already holds the turn.

    ``run_id`` binds the admitted run to the new generation in the same transaction.
    """
    _require_identity(conversation_id)
    _require_identity(attempt_id)
    if run_id is not None:
        _require_identity(run_id)
    if approval_resume_job_id is not None:
        _require_identity(approval_resume_job_id)
        if run_id is None:
            raise ValueError("Approval resume requires its exact root run")
    if continuation_job_id is not None:
        _require_identity(continuation_job_id)
        if run_id is None or approval_resume_job_id is not None:
            raise ValueError("Continuation requires one exact root recovery operation")
    tenant = resolved_tenant_name()
    if tenant is None:
        raise ValueError("Root-turn acquisition requires a tenant")
    owner_id = uuid.uuid4()
    run_root_call_id = None
    expires_at = sa.func.clock_timestamp() + timedelta(seconds=ROOT_TURN_LEASE_SECONDS)
    statement = (
        insert(_LEASE)
        .values(
            conversation_id=conversation_id,
            generation=1,
            owner_id=owner_id,
            attempt_id=attempt_id,
            expires_at=expires_at,
        )
        .on_conflict_do_update(
            index_elements=[_LEASE.c.conversation_id],
            set_={
                "generation": _LEASE.c.generation + 1,
                "owner_id": owner_id,
                "attempt_id": attempt_id,
                "expires_at": expires_at,
            },
            where=sa.or_(_LEASE.c.owner_id.is_(None), _LEASE.c.expires_at <= sa.func.clock_timestamp()),
        )
        .returning(_LEASE.c.generation)
    )
    with _authority_errors():
        async with get_async_session() as session, session.begin():
            await _bound_transaction(session)
            from framework.batch.job_store import current_job_claim
            from framework.services.response_write_fences import fence_active_job_claim_in_session

            actual_claim = current_job_claim()
            if actual_claim is not None:
                await fence_active_job_claim_in_session(session, actual_claim)
            # A rejected UPSERT still locks the conflicting row. Busy waiters must
            # not queue those locks ahead of the current owner's fenced writes.
            current = (
                await session.execute(
                    sa.select(
                        _LEASE.c.owner_id.is_not(None),
                        _LEASE.c.expires_at > sa.func.clock_timestamp(),
                    ).where(_LEASE.c.conversation_id == conversation_id)
                )
            ).first()
            if current is not None and current[0] and current[1]:
                return None
            generation = await session.scalar(statement)
            if generation is None:
                return None
            if approval_resume_job_id is not None:
                from framework.services.response_write_fences import resume_root_writer_for_approval_in_session

                run_root_call_id = await resume_root_writer_for_approval_in_session(
                    session,
                    RootTurnAuthority(conversation_id, owner_id, generation, attempt_id, tenant),
                    run_id,
                    approval_resume_job_id,
                )
            elif continuation_job_id is not None:
                from framework.services.response_write_fences import resume_root_writer_for_continuation_in_session

                if current is None or not current[0]:
                    raise RootTurnAuthorityLost("Foreground continuation requires an expired actual owner")
                run_root_call_id = await resume_root_writer_for_continuation_in_session(
                    session,
                    RootTurnAuthority(conversation_id, owner_id, generation, attempt_id, tenant),
                    run_id,
                    continuation_job_id,
                )
            elif run_id is not None:
                bound = (
                    (
                        await session.execute(
                            sa.text(
                                "UPDATE conversation_runs SET root_turn_generation=:generation "
                                "WHERE id=:run_id AND conversation_id=:conversation_id "
                                "AND status IN ('queued','running') RETURNING id, root_call_id"
                            ),
                            {"generation": generation, "run_id": run_id, "conversation_id": conversation_id},
                        )
                    )
                    .mappings()
                    .one_or_none()
                )
                if bound is None or not bound["root_call_id"]:
                    raise RootTurnAuthorityLost("Root run has no actual executable root")
                run_root_call_id = bound["root_call_id"]
                from framework.services.response_write_fences import register_root_writer_in_session

                await register_root_writer_in_session(
                    session,
                    RootTurnAuthority(conversation_id, owner_id, generation, attempt_id, tenant),
                    run_id,
                    run_root_call_id,
                )
            conversation_metadata = await session.scalar(
                sa.text("SELECT extra_metadata FROM conversations WHERE id=:conversation_id"),
                {"conversation_id": conversation_id},
            )
    return RootTurnGrant(
        RootTurnAuthority(conversation_id, owner_id, generation, attempt_id, tenant),
        replaced_expired_owner=current is not None and bool(current[0]),
        unconsumed_receipt_seqs=unconsumed_receipt_seqs(conversation_metadata or {}),
        run_id=run_id,
        root_call_id=run_root_call_id,
    )


async def renew_root_turn(authority: RootTurnAuthority) -> None:
    """An expired owner cannot resurrect itself, even before takeover."""
    _require_authority(authority)
    with _authority_errors():
        async with get_async_session() as session, session.begin():
            await _bound_transaction(session)
            # Lock first so the expiry check below runs after any wait behind fenced writers.
            await session.execute(
                sa.select(_LEASE.c.conversation_id)
                .where(_LEASE.c.conversation_id == authority.conversation_id)
                .with_for_update()
            )
            renewed = await session.scalar(
                sa.update(_LEASE)
                .where(
                    _matches(authority),
                    _LEASE.c.expires_at > sa.func.clock_timestamp(),
                )
                .values(expires_at=sa.func.clock_timestamp() + timedelta(seconds=ROOT_TURN_LEASE_SECONDS))
                .returning(_LEASE.c.generation)
            )
            if renewed is None:
                raise RootTurnAuthorityLost("Root-turn lease was expired or replaced")


async def release_root_turn(authority: RootTurnAuthority) -> None:
    """Revoke this exact owner's authority while retaining its generation."""
    _require_authority(authority)
    with _authority_errors():
        async with get_async_session() as session, session.begin():
            await _bound_transaction(session)
            released = await session.scalar(
                sa.update(_LEASE)
                .where(_matches(authority))
                .values(
                    owner_id=None,
                    attempt_id=None,
                    expires_at=None,
                )
                .returning(_LEASE.c.generation)
            )
            if released is None:
                raise RootTurnAuthorityLost("Root-turn owner was replaced or released")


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


@contextmanager
def bind_root_turn(lease: RootTurnLease) -> Iterator[None]:
    """Bind in the consuming task, even when acquisition ran in a helper task.

    Request resources can be handed to a detached execution task. Restore the
    previous value rather than moving a ContextVar token between task contexts.
    """
    lease.check()
    previous = current_root_turn()
    if previous is not None and previous is not lease:
        raise ValueError("A root task cannot own two conversation turns")
    lease.owner_task = asyncio.current_task()
    _current_root_turn.set(lease)
    try:
        yield
    finally:
        _current_root_turn.set(previous)


@contextmanager
def detached_root_turn() -> Iterator[None]:
    """Write as an independent writer, outside any bound turn."""
    token = _current_root_turn.set(None)
    try:
        yield
    finally:
        _current_root_turn.reset(token)


async def fence_current_root_turn(session: AsyncSession, conversation_id: str) -> None:
    """Fence the caller's transaction before a protected write to ``conversation_id``.

    Repeated fences in one transaction share its row lock and validation.
    Writers outside a bound turn (input admission, outbox, background children)
    and writes to other conversations are independent and not fenced.
    """
    from framework.services.response_write_fences import fence_generated_writer_in_session

    if await fence_generated_writer_in_session(session, conversation_id):
        return
    lease = current_root_turn()
    if lease is None or conversation_id != lease.authority.conversation_id:
        return
    lease.check()
    authority = lease.authority
    transaction = session.sync_session.get_nested_transaction() or session.sync_session.get_transaction()
    if transaction is not None and session.info.get("root_turn_fence") == (transaction, authority):
        return
    try:
        await fence_root_turn_transaction(session, authority)
    except (RootTurnAuthorityLost, RootTurnAuthorityUnavailable) as exc:
        lease.revoke(exc)
        raise
    transaction = session.sync_session.get_nested_transaction() or session.sync_session.get_transaction()
    session.info["root_turn_fence"] = (transaction, authority)


async def fence_current_root_run(session: AsyncSession, run_id: str) -> None:
    """Fence whole-turn lifecycle writes independently of a chosen response scope."""
    from framework.services.response_write_fences import fence_run_owner_in_session

    await fence_run_owner_in_session(session, run_id)


async def fence_root_turn_transaction(session: AsyncSession, authority: RootTurnAuthority) -> None:
    """Validate and retain the exact authority fence until the caller commits."""
    _require_authority(authority)
    db = await get_database()
    if session.bind is not db.engine:
        raise ValueError("Root-turn guard requires the canonical tenant session")
    with _authority_errors():
        valid = await session.scalar(
            _FENCE_SQL,
            {
                "conversation_id": authority.conversation_id,
                "owner_id": authority.owner_id,
                "generation": authority.generation,
                "attempt_id": authority.attempt_id,
                "lock_timeout": _FENCE_LOCK_TIMEOUT,
            },
        )
    if not valid:
        raise RootTurnAuthorityLost("Root-turn lease was expired or replaced")


@asynccontextmanager
async def guard_root_turn_transaction(session: AsyncSession, authority: RootTurnAuthority) -> AsyncIterator[None]:
    """Own one transaction on the caller's canonical tenant session; retain the fence through commit.

    Enter before touching protected rows. Do not commit, roll back, or await external work inside the guard.
    """
    _require_authority(authority)
    if session.in_transaction():
        raise ValueError("Root-turn guard requires a session without an existing transaction")
    with _authority_errors():
        async with session.begin():
            await fence_root_turn_transaction(session, authority)
            yield


# The response guard extends this owner; consumers must not invent another root coordinator.
from framework.services.response_write_fences import (  # noqa: E402
    WriterIntentTarget as WriterIntentTarget,
    WriterIssuer as WriterIssuer,
    capture_current_writer_in_session as capture_current_writer_in_session,
    guard_saved_writer_in_session as guard_saved_writer_in_session,
    register_writer_intent_in_session as register_writer_intent_in_session,
    release_writer_intent_in_session as release_writer_intent_in_session,
)
