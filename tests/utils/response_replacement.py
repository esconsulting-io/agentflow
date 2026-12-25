"""Exercise response replacement without first selecting a winning variant."""

from collections.abc import Sequence

from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.database import response_write_fences
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.utils.db_session import write_scope


async def mark_conversation_parts_replaced_by_root_call_ids(
    store: ConversationPartStore,
    conversation_id: str,
    root_call_ids: Sequence[str],
    *,
    session: AsyncSession | None = None,
) -> list[tuple[str, str | None]]:
    """Mark active response parts under the given root executions as replaced.

    The compare-variant counterpart to ``mark_conversation_parts_replaced``.
    Selecting a variant discards its siblings, and siblings are interleaved
    with the winner by ``seq`` — so a seq-range cascade cannot express it.
    Each variant is its own root execution, which makes ``root_call_id`` the
    natural key. The shared user prompt belongs to variant 0's root but must
    survive regardless of which answer is selected.

    Returns ``(part_id, call_id)`` for each part flipped to ``replaced_at``,
    so the caller can drive the discarded variants' artifacts to a terminal
    status exactly as the regenerate path does.

    Takes the same conversations-row ``SELECT ... FOR UPDATE`` as the
    regenerate cascade so a select racing a regenerate (or an in-flight part
    insert) serializes at the conversation level, and bumps the same version
    counters so streaming subscribers observe the change.
    """
    if not root_call_ids:
        return []
    try:
        replaced_parts: list[tuple[str, str | None]] = []
        async with write_scope(store.db, session) as scoped:
            await response_write_fences.revoke_response_writers_in_session(
                scoped, conversation_id, root_call_ids=list(root_call_ids)
            )
            await scoped.execute(
                text("SELECT id FROM conversations WHERE id = :conversation_id FOR UPDATE"),
                {"conversation_id": conversation_id},
            )
            replaced_parts = await store._replace_response_roots_in_session(scoped, conversation_id, root_call_ids)
        if replaced_parts and session is None:
            await notify_conversation_stream_changed(conversation_id)
        return replaced_parts
    except SQLAlchemyError as e:
        e.add_note(
            "Failed to mark conversation parts replaced by root_call_ids "
            f"conversation_id={conversation_id} root_call_ids={list(root_call_ids)}"
        )
        raise
