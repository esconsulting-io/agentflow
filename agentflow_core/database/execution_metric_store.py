"""Persistence and aggregate queries for execution metrics."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from sqlalchemy import Select, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.database.base import ExecutionMetricData
from agentflow_core.database.migration_models import ExecutionMetric
from agentflow_core.execution_contract import ExecutionType
from agentflow_core.utils.db_session import session_scope, write_scope

if TYPE_CHECKING:
    from agentflow_core.database.postgresql import PostgreSQLSessionPool


def conversation_metrics_query(conversation_id: str) -> Select[tuple[ExecutionMetric]]:
    stmt = (
        select(ExecutionMetric)
        .where(ExecutionMetric.conversation_id == conversation_id)
        .order_by(ExecutionMetric.timestamp)
    )

    return stmt


def execution_metric_to_data(db_metric: ExecutionMetric) -> ExecutionMetricData:
    return ExecutionMetricData(
        id=db_metric.id,
        call_id=db_metric.call_id,
        conversation_id=db_metric.conversation_id,
        execution_type=ExecutionType(db_metric.execution_type),
        total_tokens=db_metric.total_tokens,
        input_tokens=db_metric.input_tokens,
        output_tokens=db_metric.output_tokens,
        total_cost=db_metric.total_cost,
        llm_calls=db_metric.llm_calls,
        models_used=db_metric.models_used or [],
        duration_ms=db_metric.duration_ms,
        success=db_metric.success,
        error_type=db_metric.error_type,
        error_message=db_metric.error_message,
        custom_metrics=db_metric.custom_metrics,
        timestamp=db_metric.timestamp,
    )


@dataclass(frozen=True, slots=True)
class ExecutionMetricStore:
    db: "PostgreSQLSessionPool"

    async def create_execution_metric(
        self, metric: ExecutionMetricData, *, session: AsyncSession | None = None
    ) -> ExecutionMetricData:
        """Create a new execution metric record."""
        try:
            async with write_scope(self.db, session) as session:
                db_metric = ExecutionMetric(
                    id=metric.id,
                    call_id=metric.call_id,
                    conversation_id=metric.conversation_id,
                    execution_type=metric.execution_type.value,
                    total_tokens=metric.total_tokens,
                    input_tokens=metric.input_tokens,
                    output_tokens=metric.output_tokens,
                    total_cost=metric.total_cost,
                    llm_calls=metric.llm_calls,
                    models_used=metric.models_used,
                    duration_ms=metric.duration_ms,
                    success=metric.success,
                    error_type=metric.error_type,
                    error_message=metric.error_message,
                    custom_metrics=metric.custom_metrics,
                    timestamp=metric.timestamp,
                )
                session.add(db_metric)
                await session.flush()  # load server defaults before the scope commits
                return execution_metric_to_data(db_metric)

        except SQLAlchemyError as e:
            e.add_note(f"Failed to create execution metric {metric.id}")
            raise

    async def get_execution_metrics(
        self, call_id: str, *, session: AsyncSession | None = None
    ) -> list[ExecutionMetricData]:
        """Get execution metrics for a call."""
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = (
                    select(ExecutionMetric)
                    .where(ExecutionMetric.call_id == call_id)
                    .order_by(ExecutionMetric.timestamp)
                )

                result = await scoped.execute(stmt)
                metrics = result.scalars().all()

                return [execution_metric_to_data(m) for m in metrics]

        except SQLAlchemyError as e:
            e.add_note(f"Failed to get execution metrics for call {call_id}")
            raise

    async def get_conversation_metrics(
        self, conversation_id: str, *, call_ids: list[str] | None = None, session: AsyncSession | None = None
    ) -> list[ExecutionMetricData]:
        """Get all execution metrics for a conversation."""
        try:
            async with session_scope(self.db, session) as scoped:
                stmt = conversation_metrics_query(conversation_id)
                if call_ids is not None:
                    stmt = stmt.where(ExecutionMetric.call_id.in_(call_ids))
                result = await scoped.execute(stmt)
                metrics = result.scalars().all()

                return [execution_metric_to_data(m) for m in metrics]

        except SQLAlchemyError as e:
            e.add_note(f"Failed to get conversation metrics for {conversation_id}")
            raise
