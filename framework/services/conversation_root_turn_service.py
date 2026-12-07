"""PostgreSQL root-turn authority. Transactions here must contain database work only.

One renewable owner per conversation runs root turns. Acquisition, renewal and
release own short transactions; protected writers fence their own transaction
against the bound owner, so an expired or replaced owner can never write.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
import uuid

import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.connection import get_async_session, resolved_tenant_name
from framework.database.migration_models import ConversationRootTurnLease
from framework.execution.root_turn_authority import (
    RootTurnAuthority,
    RootTurnAuthorityLost,
    RootTurnAuthorityUnavailable,
    current_root_turn,
    fence_root_turn_transaction,
    require_root_turn_authority,
    require_root_turn_identity,
    root_turn_authority_errors,
)
from framework.services.child_notice_receipts import unconsumed_receipt_seqs
from framework.services.response_write_fences import (
    fence_active_job_claim_in_session,
    fence_generated_writer_in_session,
    fence_run_owner_in_session,
    register_root_writer_in_session,
    resume_root_writer_for_approval_in_session,
    resume_root_writer_for_continuation_in_session,
)

ROOT_TURN_LEASE_SECONDS = 60
ROOT_TURN_RENEWAL_SECONDS = 20
_LEASE = ConversationRootTurnLease.__table__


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


def _matches(authority: RootTurnAuthority):
    return sa.and_(
        _LEASE.c.conversation_id == authority.conversation_id,
        _LEASE.c.owner_id == authority.owner_id,
        _LEASE.c.generation == authority.generation,
        _LEASE.c.attempt_id == authority.attempt_id,
    )


async def _bound_transaction(session: AsyncSession) -> None:
    """Bound a transaction this module owns end to end."""
    await session.execute(
        sa.text(
            "SELECT set_config('lock_timeout', '5s', true), "
            "set_config('statement_timeout', '10s', true), "
            "set_config('idle_in_transaction_session_timeout', '10s', true)"
        )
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
    require_root_turn_identity(conversation_id)
    require_root_turn_identity(attempt_id)
    if run_id is not None:
        require_root_turn_identity(run_id)
    if approval_resume_job_id is not None:
        require_root_turn_identity(approval_resume_job_id)
        if run_id is None:
            raise ValueError("Approval resume requires its exact root run")
    if continuation_job_id is not None:
        require_root_turn_identity(continuation_job_id)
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
    with root_turn_authority_errors():
        async with get_async_session() as session, session.begin():
            await _bound_transaction(session)
            from framework.batch.job_store import current_job_claim  # noqa: PLC0415  # LAYER-1: cycle with job_store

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
                run_root_call_id = await resume_root_writer_for_approval_in_session(
                    session,
                    RootTurnAuthority(conversation_id, owner_id, generation, attempt_id, tenant),
                    run_id,
                    approval_resume_job_id,
                )
            elif continuation_job_id is not None:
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
    require_root_turn_authority(authority)
    with root_turn_authority_errors():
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
    require_root_turn_authority(authority)
    with root_turn_authority_errors():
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


async def fence_current_root_turn(session: AsyncSession, conversation_id: str) -> None:
    """Fence the caller's transaction before a protected write to ``conversation_id``.

    Repeated fences in one transaction share its row lock and validation.
    Writers outside a bound turn (input admission, outbox, background children)
    and writes to other conversations are independent and not fenced.
    """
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
    await fence_run_owner_in_session(session, run_id)


@asynccontextmanager
async def guard_root_turn_transaction(session: AsyncSession, authority: RootTurnAuthority) -> AsyncIterator[None]:
    """Own one transaction on the caller's canonical tenant session; retain the fence through commit.

    Enter before touching protected rows. Do not commit, roll back, or await external work inside the guard.
    """
    require_root_turn_authority(authority)
    if session.in_transaction():
        raise ValueError("Root-turn guard requires a session without an existing transaction")
    with root_turn_authority_errors():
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
