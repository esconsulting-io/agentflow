"""PostgreSQL root-turn authority. Transactions here must contain database work only.

One renewable owner per conversation runs root turns. Acquisition, renewal and
release own short transactions; protected writers fence their own transaction
against the bound owner, so an expired or replaced owner can never write.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import TYPE_CHECKING

from sqlalchemy.ext.asyncio import AsyncSession

from framework.database.memory_checkpoint_store import MemoryCheckpointStore
from framework.job_control.root_turn_authority import (
    RootTurnAuthority,
    RootTurnAuthorityLost,
    RootTurnAuthorityUnavailable,
    current_root_turn,
    fence_root_turn_transaction,
    require_root_turn_authority,
    root_turn_authority_errors,
)
from framework.response_write_fences import (
    fence_generated_writer_in_session,
    require_non_replay_writer,
)

if TYPE_CHECKING:
    from framework.database.postgresql import PostgreSQLDatabase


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


async def _fence_checkpoint_writer(session: AsyncSession, conversation_id: str) -> None:
    require_non_replay_writer()
    await fence_current_root_turn(session, conversation_id)


def memory_checkpoint_store(db: PostgreSQLDatabase) -> MemoryCheckpointStore:
    return MemoryCheckpointStore(db, _fence_checkpoint_writer)
