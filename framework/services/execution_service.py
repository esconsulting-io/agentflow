"""
Execution service for managing tool calls, agent executions, and metrics.
"""
import uuid
from datetime import datetime, timezone
from typing import Any

from framework.database.base import ConversationPartData, ExecutionMetricData
from framework.database.connection import get_database
from framework.utils.datetime_utils import utc_now_naive
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import ExecutionType
from framework.models.executable import ExecutionContext, ExecutionMetrics

logger = get_logger()


class ExecutionService:
    """Service for managing tool/sub-agent executions and metrics.

    All execution records are persisted to the conversation_parts table.
    """

    @staticmethod
    async def log_execution_metrics(
        call_id: str,
        conversation_id: str,
        execution_type: ExecutionType,
        metrics: ExecutionMetrics,
    ) -> ExecutionMetricData | None:
        """Log execution metrics for a call."""
        custom_metrics = dict(metrics.custom_metrics or {})
        if execution_type == ExecutionType.AGENT:
            required_keys = (
                "primary_model",
                "primary_total_tokens",
                "primary_context_window_size",
                "primary_context_usage_percentage",
            )
            missing_keys = [k for k in required_keys if custom_metrics.get(k) is None]
            if missing_keys:
                raise ValueError(
                    f"Missing required primary custom metrics for call_id={call_id}: {missing_keys}"
                )

        metric_data = ExecutionMetricData(
            metric_id=f"metric_{uuid.uuid4().hex[:12]}",
            call_id=call_id,
            conversation_id=conversation_id,
            execution_type=execution_type,
            total_tokens=metrics.total_tokens,
            input_tokens=metrics.input_tokens,
            output_tokens=metrics.output_tokens,
            total_cost=metrics.total_cost,
            llm_calls=metrics.llm_calls,
            models_used=metrics.models_used,
            duration_ms=int(metrics.duration * 1000) if metrics.duration else None,
            success=metrics.success,
            error_type=metrics.error_type,
            error_message=metrics.error_message,
            custom_metrics=metrics.custom_metrics,
            timestamp=utc_now_naive(),
        )
        db = await get_database()
        return await db.create_execution_metric(metric_data)

    @staticmethod
    async def log_execution_context_metrics(context: ExecutionContext) -> ExecutionMetricData | None:
        """Log metrics from an execution context."""
        if not context.call_id:
            return None
        llm_metrics = context.get_llm_metrics()
        return await ExecutionService.log_execution_metrics(
            call_id=context.call_id,
            conversation_id=context.conversation_id or "unknown",
            execution_type=ExecutionType.AGENT,
            metrics=ExecutionMetrics(
                total_tokens=llm_metrics["total_tokens"],
                input_tokens=llm_metrics["input_tokens"],
                output_tokens=llm_metrics["output_tokens"],
                total_cost=llm_metrics["total_cost"],
                llm_calls=llm_metrics["llm_calls"],
                models_used=llm_metrics["models_used"],
                custom_metrics=context.get_custom_metrics(),
            ),
        )

    @staticmethod
    async def get_execution_metrics(call_id: str) -> list[ExecutionMetricData]:
        """Get all metrics for an execution."""
        db = await get_database()
        return await db.get_execution_metrics(call_id)

    @staticmethod
    async def get_conversation_metrics(conversation_id: str) -> list[ExecutionMetricData]:
        """Get all metrics for a conversation."""
        db = await get_database()
        return await db.get_conversation_metrics(conversation_id)

    @staticmethod
    async def get_conversation_metrics_summary(conversation_id: str) -> dict[str, Any]:
        """Get aggregated metrics summary for a conversation."""
        db = await get_database()
        return await db.get_metrics_summary(conversation_id)

    @staticmethod
    async def get_execution_stats(conversation_id: str | None = None, start_date: datetime | None = None,
                                  end_date: datetime | None = None) -> dict[str, Any]:
        """Get execution statistics with optional filters."""
        db = await get_database()
        if start_date and end_date:
            return await db.get_usage_stats(start_date, end_date)

        if conversation_id:
            parts = await db.get_conversation_parts(conversation_id, limit=10000)
            executions = [p for p in parts if p.part_type in ("tool", "sub_agent")]
            completed = [e for e in executions if e.status == "completed"]
            completed_with_duration = [e for e in completed if e.duration_ms]

            tool_counts: dict[str, int] = {}
            for execution in executions:
                name = execution.tool_name or "unknown"
                tool_counts[name] = tool_counts.get(name, 0) + 1

            return {
                "conversation_id": conversation_id,
                "total_executions": len(executions),
                "completed_executions": len(completed),
                "failed_executions": len([e for e in executions if e.status == "failed"]),
                "running_executions": len([e for e in executions if e.status == "running"]),
                "success_rate": len(completed) / len(executions) if executions else 0,
                "avg_duration_ms": sum(e.duration_ms for e in completed_with_duration) / len(completed_with_duration) if completed_with_duration else 0,
                "tool_usage": tool_counts,
                "metrics_summary": await db.get_metrics_summary(conversation_id),
            }

        return {}

    @staticmethod
    async def cancel_execution(call_id: str) -> bool:
        """Mark an execution as cancelled."""
        result = await ExecutionService.complete_execution_part(
            part_id=call_id,
            status="cancelled",
            error_info={"error": "Execution was cancelled by user request"},
        )
        return result is not None

    @staticmethod
    async def fail_execution(
        call_id: str,
        error_message: str,
        error_type: str = "ExecutionError",
        error_details: dict[str, Any] | None = None,
    ) -> bool:
        """Mark an execution as failed with error information."""
        error_info = {
            "error": error_message,
            "error_type": error_type,
            "details": error_details or {},
        }
        result = await ExecutionService.complete_execution_part(
            part_id=call_id, status="failed", error_info=error_info
        )
        return result is not None

    # ── conversation_parts write methods ──

    @staticmethod
    async def start_execution_part(
        call_id: str,
        conversation_id: str,
        tool_name: str,
        part_type: str,
        input_data: dict[str, Any],
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        display_metadata: dict[str, Any] | None = None,
        seq: int = 0,
    ) -> ConversationPartData:
        """Write a tool or sub_agent part to conversation_parts with status=running."""
        db = await get_database()
        return await db.create_conversation_part(ConversationPartData(
            part_id=call_id,
            conversation_id=conversation_id,
            part_type=part_type,
            seq=seq,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id or call_id,
            tool_name=tool_name,
            input_data=input_data,
            status="running",
            display_metadata=display_metadata,
            started_at=utc_now_naive(),
        ))

    @staticmethod
    async def complete_execution_part(
        part_id: str,
        output_data: dict[str, Any] | None = None,
        error_info: dict[str, Any] | None = None,
        status: str = "completed",
    ) -> ConversationPartData | None:
        """Update a conversation_part with completion data."""
        db = await get_database()
        completed_at = utc_now_naive()

        # Read the original to compute duration
        parts = await db.get_parts_by_call_id(part_id)
        original = next((p for p in parts if p.part_id == part_id), None)
        duration_ms = None
        if original and original.started_at:
            duration_ms = int((completed_at - original.started_at).total_seconds() * 1000)

        return await db.update_conversation_part(part_id, {
            "output_data": output_data,
            "error_info": error_info,
            "completed_at": completed_at,
            "duration_ms": duration_ms,
            "status": status,
        })

    @staticmethod
    async def record_text_segment(
        conversation_id: str,
        call_id: str,
        parent_call_id: str | None,
        root_call_id: str | None,
        content: str,
        seq: int,
        extra_metadata: dict[str, Any] | None = None,
        part_id: str | None = None,
        status: str | None = None,
    ) -> ConversationPartData:
        """Write an agent text segment as a conversation_part."""
        db = await get_database()
        generated_part_id = part_id or f"seg_{uuid.uuid4().hex[:12]}"
        return await db.create_conversation_part(ConversationPartData(
            part_id=generated_part_id,
            conversation_id=conversation_id,
            part_type="agent",
            seq=seq,
            content=content,
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            started_at=utc_now_naive(),
            extra_metadata=extra_metadata,
            status=status,
        ))

    @staticmethod
    async def record_delegated_query(
        conversation_id: str,
        parent_call_id: str,
        root_call_id: str | None,
        content: str,
        seq: int,
    ) -> ConversationPartData:
        """Write the delegated query as a user part inside a sub-agent scope."""
        db = await get_database()
        part_id = f"dq_{uuid.uuid4().hex[:12]}"
        return await db.create_conversation_part(ConversationPartData(
            part_id=part_id,
            conversation_id=conversation_id,
            part_type="user",
            seq=seq,
            content=content,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            started_at=utc_now_naive(),
        ))
