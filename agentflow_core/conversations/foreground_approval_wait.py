"""Recognize foreground approval events and verify their stored conversation waits."""

from typing import Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.conversations.chat_event_fields import event_call_ids, event_metadata, event_type_value
from agentflow_core.database.connection import tenant_session_scope


def is_foreground_approval_event(event: Any) -> bool:
    call_id, parent, root = event_call_ids(event)
    return (
        event_type_value(event) == "approval_required"
        and call_id is not None
        and root is not None
        and event_metadata(event).get("approval_wait_protocol") == "foreground_v1"
    )


async def require_parked_foreground_approval(run_id: str, *, session: AsyncSession | None = None) -> None:
    """An event cannot turn an arbitrary unfinished stream into a durable wait."""
    async with tenant_session_scope(session) as read_session:
        valid = await read_session.scalar(
            sa.text("""
            SELECT EXISTS (
                SELECT 1 FROM foreground_approval_checkpoints checkpoint
                JOIN conversation_runs run ON run.id=checkpoint.run_id
                JOIN approval_dispatch_waits wait ON wait.job_id=checkpoint.job_id
                JOIN batch_jobs job ON job.id=checkpoint.job_id
                WHERE run.id=:run_id AND run.status='waiting_for_user'
                  AND checkpoint.parked_at IS NOT NULL AND checkpoint.started_at IS NULL
                  AND wait.protocol='foreground_v1' AND job.status IN ('queued','processing')
            )
        """),
            {"run_id": run_id},
        )
    if not valid:
        raise PermissionError("Run has no drained foreground approval checkpoint")
