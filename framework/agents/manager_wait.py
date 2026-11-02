"""A background manager's wait for the background children it dispatched.

A delegated sub-agent running as a background job may dispatch background
children of its own. When its turn completes while one of them is unfinished,
the invocation stays open instead of finishing: it frees its worker slot, waits
for input to reach its scope (a child notice from
``framework.batch.delegated_parent`` or a parent message), then takes another
turn. Its job keeps its claim, heartbeat and cancellation registration
throughout, so Stop and claim recovery treat a waiting manager like a running one.
"""

from __future__ import annotations

import contextlib

import sqlalchemy as sa

from framework.cancellation import OperationCancelled, await_with_cancellation
from framework.database.connection import get_database
from framework.models.executable import ExecutionContext
from framework.services.conversation_service import ConversationService
from framework.utils.conversation_stream_notifications import (
    capture_conversation_stream_wake_cursor,
    wait_for_conversation_stream_change,
)
from framework.workers.batch_capacity import idle_job_capacity

# Stream wakes end a wait early; this bounds a missed wake or a child that ended without one.
MANAGER_WAIT_POLL_SECONDS = 5.0

# A child is unfinished while its job runs or while a live notice about it is
# still on its way: a committed outbox intent or a queued delivery job. A dead
# intent or a failed delivery no longer holds the manager open.
_UNFINISHED_CHILDREN_SQL = sa.text("""
    SELECT EXISTS (
        SELECT 1 FROM batch_jobs child
        WHERE child.metadata->'config'->>'conversation_id' = :conversation_id
          AND child.metadata->'config'->>'parent_call_id' = :parent_call_id
          AND child.metadata->>'operation' IN ('sub_agent_async', 'tool_async')
          AND (
              child.status IN ('queued', 'processing')
              OR EXISTS (
                  SELECT 1 FROM persistence_outbox notice
                  WHERE notice.handler IN ('trigger_background_follow_up', 'trigger_child_message_wake')
                    AND notice.next_retry_at < 'infinity'::timestamptz
                    AND notice.payload->>'conversation_id' = :conversation_id
                    AND notice.payload->>'job_id' = child.id
              )
              OR EXISTS (
                  SELECT 1 FROM batch_jobs delivery
                  WHERE delivery.status IN ('queued', 'processing')
                    AND delivery.metadata->>'operation' IN ('background_completion_follow_up', 'child_message_wake')
                    AND delivery.metadata->'config'->>'conversation_id' = :conversation_id
                    AND delivery.metadata->'config'->>'child_job_id' = child.id
              )
          )
    )
""")


async def has_unfinished_children(*, conversation_id: str, parent_call_id: str) -> bool:
    db = await get_database()
    async with db.async_session_factory() as session:
        return bool(
            await session.scalar(
                _UNFINISHED_CHILDREN_SQL, {"conversation_id": conversation_id, "parent_call_id": parent_call_id}
            )
        )


async def await_manager_input(*, context: ExecutionContext, appended_part_ids: set[str]) -> bool:
    """Wait with this job's worker slot freed; True when new input awaits a turn, False once no work is owned.

    Raises ``OperationCancelled`` as soon as the invocation is stopped. The
    caller checked that this manager has unfinished children and a turn left to
    read what they send.
    """
    from framework.batch.job_store import sub_agent_async_job_id
    from framework.services.conversation_root_turn_service import current_root_turn

    conversation_id, call_id = context.conversation_id, context.call_id
    if conversation_id is None:
        raise ValueError("A manager wait requires a conversation")
    # Reacquiring a worker slot may wait behind other jobs; never do that while owning a conversation turn.
    if current_root_turn() is not None:
        raise RuntimeError("A delegated manager cannot wait while it holds a root-turn lease")
    token = context.cancellation_token
    async with idle_job_capacity(sub_agent_async_job_id(conversation_id, call_id)):
        while True:
            if token is not None and token.is_set():
                raise OperationCancelled(call_id, cancellation_token=token)
            cursor = await capture_conversation_stream_wake_cursor(conversation_id)
            unfinished = await has_unfinished_children(conversation_id=conversation_id, parent_call_id=call_id)
            # Read input after children: a notice delivered before that read is visible here.
            if await ConversationService.get_pending_injections(
                conversation_id=conversation_id, parent_call_id=call_id, exclude_part_ids=appended_part_ids
            ):
                return True
            if not unfinished:
                return False
            with contextlib.suppress(TimeoutError):
                await await_with_cancellation(
                    wait_for_conversation_stream_change(cursor, timeout_seconds=MANAGER_WAIT_POLL_SECONDS),
                    cancellation_token=token,
                    call_id=call_id,
                )


__all__ = ["MANAGER_WAIT_POLL_SECONDS", "await_manager_input", "has_unfinished_children"]
