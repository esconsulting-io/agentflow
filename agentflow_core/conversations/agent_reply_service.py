"""Collect a durable delegated reply using the conversation's existing wake stream."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.orm import aliased

from agentflow_core.batch.background_follow_up import background_follow_up_seed_part_id
from agentflow_core.database.connection import tenant_session_scope
from agentflow_core.database.conversation_stream_notifications import (
    capture_conversation_stream_wake_cursor,
    wait_for_conversation_stream_change,
)
from agentflow_core.database.job_control.job_identity import sub_agent_async_job_id
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.database.migration_models import BatchJob, ConversationPart
from agentflow_core.exceptions import ToolError
from agentflow_core.execution.runtime_context import ToolRuntimeContext
from agentflow_core.execution_contract import build_execution_part_id, build_execution_response_part_id
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from sqlalchemy.engine import Row
    from sqlalchemy.ext.asyncio import AsyncSession


async def _read_reply_state(*, job_id: str, response_id: str, session: AsyncSession | None = None) -> Row[Any]:
    """The accepting attempt's status, its persisted reply and its root receipt's seq, in one read."""
    receipt = aliased(ConversationPart)
    async with tenant_session_scope(session) as read_session:
        return (
            await read_session.execute(
                sa.select(BatchJob.status, ConversationPart.output_data, receipt.seq.label("receipt_seq"))
                .select_from(BatchJob)
                .outerjoin(ConversationPart, ConversationPart.id == response_id)
                .outerjoin(receipt, receipt.id == background_follow_up_seed_part_id(job_id))
                .where(BatchJob.id == job_id)
            )
        ).one()


async def await_delegated_reply(
    *, conversation_id: str, call_id: str, tool_name: str, runtime: ToolRuntimeContext
) -> JsonObject:
    """Wait for the accepting attempt, never the prior result at the stable task address.

    Admission already checked ownership. Capture the wake cursor before reading
    durable state so completion between the read and subscription cannot be lost.
    No connection or transaction is retained while the agent works.
    """
    job_id = sub_agent_async_job_id(conversation_id, call_id)
    response_id = build_execution_response_part_id(build_execution_part_id(conversation_id, call_id))
    while True:
        cursor = await capture_conversation_stream_wake_cursor(conversation_id)
        row = await _read_reply_state(job_id=job_id, response_id=response_id)
        if row.receipt_seq is not None:
            runtime.observed_seqs.append(row.receipt_seq)
            lease = current_root_turn()
            if lease is not None and lease.authority.conversation_id == conversation_id:
                lease.input_receipt_seqs.add(row.receipt_seq)
        if row.status == "completed" and row.receipt_seq is not None:
            if not isinstance(row.output_data, dict):
                raise ValueError("Completed delegated turn has no persisted reply")
            return row.output_data
        if row.status == "cancelled" or (row.status == "failed" and row.receipt_seq is not None):
            raise ToolError(
                f"The receiving agent's turn {row.status}.",
                tool_name=tool_name,
                error_type="AGENT_REPLY_FAILED",
                is_retryable=False,
                details={"status": row.status, "response": row.output_data},
            )
        await wait_for_conversation_stream_change(cursor)
