"""Bind lifecycle writes to the generation and writer of the current turn."""

from __future__ import annotations

from typing import TYPE_CHECKING

from agentflow_core.database.conversation_run_store import ConversationRunStore
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.database.response_write_fences import (
    fence_run_admission_in_session,
    fence_run_owner_in_session,
    seal_root_writer_in_session,
)

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


def _bound_root_turn_generation(conversation_id: str) -> int | None:
    """Runs created inside a bound turn belong to its generation."""
    lease = current_root_turn()
    if lease is None or lease.authority.conversation_id != conversation_id:
        return None
    return lease.authority.generation


def conversation_run_store(db: PostgreSQLSessionPool) -> ConversationRunStore:
    return ConversationRunStore(
        db=db,
        fence_admission=fence_run_admission_in_session,
        generation_for=_bound_root_turn_generation,
        fence_run=fence_run_owner_in_session,
        seal_writer=seal_root_writer_in_session,
    )
