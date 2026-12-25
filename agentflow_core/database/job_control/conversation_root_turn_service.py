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

from agentflow_core.database.job_control.root_turn_authority import (
    RootTurnAuthority,
    fence_root_turn_transaction,
    require_root_turn_authority,
    root_turn_authority_errors,
)
from agentflow_core.database.memory_checkpoint_store import MemoryCheckpointStore
from agentflow_core.database.response_write_fences import (
    fence_current_root_turn,
    require_non_replay_writer,
)

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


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


def memory_checkpoint_store(db: PostgreSQLSessionPool) -> MemoryCheckpointStore:
    return MemoryCheckpointStore(db, _fence_checkpoint_writer)
