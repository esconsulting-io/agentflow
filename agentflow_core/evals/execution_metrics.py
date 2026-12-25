"""SQL aggregates of the agent executions behind evaluation attempts: tokens, durations and approval waits."""

from __future__ import annotations

from typing import Any

from sqlalchemy import DateTime, Select, and_, case, cast as sql_cast, func, literal, select

from agentflow_core.database.migration_models import ConversationPart, ConversationRun, ExecutionMetric
from agentflow_core.execution_contract import ExecutionType


def execution_metrics_select(conversation_ids: Select[Any]) -> Select[Any]:
    """Per-conversation agent execution aggregates; root rows are those joined to their conversation run."""
    successful_root_duration = and_(
        ConversationRun.id.is_not(None),
        ConversationRun.status == "completed",
        ExecutionMetric.success.is_(True),
        ExecutionMetric.duration_ms.is_not(None),
    )
    root_execution_duration = and_(
        ConversationRun.id.is_not(None),
        ExecutionMetric.duration_ms.is_not(None),
    )
    # Union overlapping gates before subtracting them: parallel approvals are one wall-clock wait.
    gates = (
        select(
            ConversationPart.conversation_id,
            ConversationPart.root_call_id,
            func.range_agg(
                func.tstzrange(
                    sql_cast(ConversationPart.extra_metadata["approval_requested_at"].astext, DateTime(timezone=True)),
                    ConversationPart.started_at,
                    "[)",
                )
            ).label("intervals"),
        )
        .where(
            ConversationPart.conversation_id.in_(conversation_ids),
            ConversationPart.extra_metadata.has_key("approval_wait_ms"),
        )
        .group_by(ConversationPart.conversation_id, ConversationPart.root_call_id)
        .cte("evaluation_approval_gates")
    )
    intervals = func.unnest(gates.c.intervals).table_valued("interval").render_derived().lateral()
    waits = (
        select(
            gates.c.conversation_id,
            gates.c.root_call_id,
            (
                func.sum(func.extract("epoch", func.upper(intervals.c.interval) - func.lower(intervals.c.interval)))
                * 1000
            ).label("wait_ms"),
        )
        .select_from(gates.join(intervals, literal(True)))
        .group_by(gates.c.conversation_id, gates.c.root_call_id)
        .cte("evaluation_approval_waits")
    )
    wait_ms = func.coalesce(waits.c.wait_ms, 0)
    active_ms = func.greatest(0, ExecutionMetric.duration_ms - wait_ms)
    return (
        select(
            ExecutionMetric.conversation_id,
            func.coalesce(func.sum(ExecutionMetric.total_tokens), 0).label("total_tokens"),
            func.coalesce(func.sum(case((successful_root_duration, active_ms), else_=0)), 0).label("root_duration_ms"),
            func.coalesce(func.sum(case((successful_root_duration, 1), else_=0)), 0).label(
                "successful_root_duration_rows"
            ),
            func.coalesce(func.sum(case((root_execution_duration, active_ms), else_=0)), 0).label(
                "execution_duration_ms"
            ),
            func.coalesce(func.sum(case((root_execution_duration, 1), else_=0)), 0).label("execution_duration_rows"),
            func.coalesce(func.sum(case((root_execution_duration, wait_ms), else_=0)), 0).label("approval_wait_ms"),
        )
        .outerjoin(
            ConversationRun,
            and_(
                ConversationRun.conversation_id == ExecutionMetric.conversation_id,
                ConversationRun.root_call_id == ExecutionMetric.call_id,
            ),
        )
        .outerjoin(
            waits,
            and_(
                waits.c.conversation_id == ExecutionMetric.conversation_id,
                waits.c.root_call_id == ExecutionMetric.call_id,
            ),
        )
        .where(
            ExecutionMetric.conversation_id.in_(conversation_ids),
            ExecutionMetric.execution_type == ExecutionType.AGENT.value,
        )
        .group_by(ExecutionMetric.conversation_id)
    )
