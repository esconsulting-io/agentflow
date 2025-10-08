"""
Execution Service

Service layer for managing tool calls, agent executions, and execution metrics.
This layer provides high-level operations for logging and tracking executions.
"""

import uuid
from datetime import datetime
from typing import Any

from framework.database.base import ExecutionMetricData, ToolCallData
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import ExecutionType
from framework.models.executable import ExecutionContext, ExecutionMetrics

logger = get_logger()


class ExecutionService:
    """Service for managing tool calls, agent executions, and metrics."""

    @staticmethod
    async def start_execution(
        call_id: str,
        conversation_id: str,
        tool_name: str,
        execution_type: ExecutionType,
        input_data: dict[str, Any],
        message_id: str | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        call_depth: int = 0,
    ) -> ToolCallData | None:
        """Start tracking a new execution (tool call or agent run)."""
        tool_call = ToolCallData(
            call_id=call_id,
            conversation_id=conversation_id,
            message_id=message_id,
            tool_name=tool_name,
            execution_type=execution_type,
            input_data=input_data,
            output_data=None,
            error_info=None,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id or call_id,
            call_depth=call_depth,
            started_at=datetime.utcnow(),
            completed_at=None,
            duration_ms=None,
            status="running",
        )

        db = await get_database()
        if db is None:
            logger.warning("Database not configured, cannot start execution tracking")
            return None
        return await db.create_tool_call(tool_call)

    @staticmethod
    async def complete_execution(
        call_id: str,
        output_data: dict[str, Any] | None = None,
        error_info: dict[str, Any] | None = None,
        status: str = "completed",
    ) -> ToolCallData | None:
        """Mark an execution as completed with results or error."""
        db = await get_database()
        if db is None:
            logger.warning("Database not configured, cannot complete execution")
            return None

        # Get the original tool call to calculate duration
        original_call = await db.get_tool_call(call_id)
        if not original_call:
            logger.warning(f"Tool call {call_id} not found for completion")
            return None

        completed_at = datetime.utcnow()
        duration_ms = int((completed_at - original_call.started_at).total_seconds() * 1000)

        updates = {
            "output_data": output_data,
            "error_info": error_info,
            "completed_at": completed_at,
            "duration_ms": duration_ms,
            "status": status,
        }

        return await db.update_tool_call(call_id, updates)

    @staticmethod
    async def get_execution(call_id: str) -> ToolCallData | None:
        """Get an execution by call ID."""
        db = await get_database()
        if db is None:
            logger.debug("Database not configured, cannot get execution")
            return None
        return await db.get_tool_call(call_id)

    @staticmethod
    async def get_conversation_executions(
        conversation_id: str, limit: int = 100, offset: int = 0
    ) -> list[ToolCallData]:
        """Get all executions for a conversation."""
        db = await get_database()
        if db is None:
            logger.debug("Database not configured, returning empty execution list")
            return []
        return await db.get_conversation_tool_calls(conversation_id, limit, offset)

    @staticmethod
    async def get_execution_hierarchy(root_call_id: str) -> list[ToolCallData]:
        """Get the full hierarchy of executions for a root call."""
        db = await get_database()
        if db is None:
            logger.debug("Database not configured, returning empty hierarchy")
            return []
        return await db.get_tool_call_hierarchy(root_call_id)

    @staticmethod
    async def log_execution_metrics(
        call_id: str,
        conversation_id: str,
        execution_type: ExecutionType,
        metrics: ExecutionMetrics,
    ) -> ExecutionMetricData | None:
        """Log execution metrics for a call."""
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
            timestamp=datetime.utcnow(),
        )

        db = await get_database()
        if db is None:
            logger.warning("Database not configured, cannot log execution metrics")
            return None
        return await db.create_execution_metric(metric_data)

    @staticmethod
    async def log_execution_context_metrics(
        context: ExecutionContext,
    ) -> ExecutionMetricData | None:
        """Log metrics from an execution context."""
        if not context.call_id:
            return None

        # Get LLM metrics from context
        llm_metrics = context.get_llm_metrics()
        custom_metrics = context.get_custom_metrics()

        # Create execution metrics
        execution_metrics = ExecutionMetrics(
            total_tokens=llm_metrics["total_tokens"],
            input_tokens=llm_metrics["input_tokens"],
            output_tokens=llm_metrics["output_tokens"],
            total_cost=llm_metrics["total_cost"],
            llm_calls=llm_metrics["llm_calls"],
            models_used=llm_metrics["models_used"],
            custom_metrics=custom_metrics,
        )

        return await ExecutionService.log_execution_metrics(
            call_id=context.call_id,
            conversation_id=context.conversation_id or "unknown",
            execution_type=ExecutionType.AGENT,  # Default, should be passed in
            metrics=execution_metrics,
        )

    @staticmethod
    async def get_execution_metrics(call_id: str) -> list[ExecutionMetricData]:
        """Get all metrics for an execution."""
        db = await get_database()
        if db is None:
            logger.debug("Database not configured, returning empty metrics list")
            return []
        return await db.get_execution_metrics(call_id)

    @staticmethod
    async def get_conversation_metrics(
        conversation_id: str,
    ) -> list[ExecutionMetricData]:
        """Get all metrics for a conversation."""
        db = await get_database()
        if db is None:
            logger.debug("Database not configured, returning empty metrics list")
            return []
        return await db.get_conversation_metrics(conversation_id)

    @staticmethod
    async def get_conversation_metrics_summary(conversation_id: str) -> dict[str, Any]:
        """Get aggregated metrics summary for a conversation."""
        db = await get_database()
        if db is None:
            logger.debug("Database not configured, returning empty metrics summary")
            return {}
        return await db.get_metrics_summary(conversation_id)

    @staticmethod
    async def get_execution_stats(
        conversation_id: str | None = None,
        start_date: datetime | None = None,
        end_date: datetime | None = None,
    ) -> dict[str, Any]:
        """Get execution statistics with optional filters."""
        db = await get_database()
        if db is None:
            logger.debug("Database not configured, returning empty stats")
            return {}

        if start_date and end_date:
            return await db.get_usage_stats(start_date, end_date)

        # Get conversation-specific stats
        if conversation_id:
            executions = await db.get_conversation_tool_calls(conversation_id, limit=1000)
            metrics_summary = await db.get_metrics_summary(conversation_id)

            # Calculate execution stats
            total_executions = len(executions)
            completed_executions = len([e for e in executions if e.status == "completed"])
            failed_executions = len([e for e in executions if e.status == "failed"])
            running_executions = len([e for e in executions if e.status == "running"])

            # Calculate average duration
            completed_with_duration = [e for e in executions if e.duration_ms and e.status == "completed"]
            avg_duration_ms = (
                sum(e.duration_ms for e in completed_with_duration) / len(completed_with_duration)
                if completed_with_duration
                else 0
            )

            # Group by tool
            tool_counts = {}
            for execution in executions:
                tool_counts[execution.tool_name] = tool_counts.get(execution.tool_name, 0) + 1

            return {
                "conversation_id": conversation_id,
                "total_executions": total_executions,
                "completed_executions": completed_executions,
                "failed_executions": failed_executions,
                "running_executions": running_executions,
                "success_rate": (completed_executions / total_executions if total_executions > 0 else 0),
                "avg_duration_ms": avg_duration_ms,
                "tool_usage": tool_counts,
                "metrics_summary": metrics_summary,
            }

        return {}

    @staticmethod
    async def cancel_execution(call_id: str) -> bool:
        """Mark an execution as cancelled."""
        return (
            await ExecutionService.complete_execution(
                call_id=call_id,
                status="cancelled",
                error_info={"error": "Execution was cancelled by user request"},
            )
            is not None
        )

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

        return (
            await ExecutionService.complete_execution(call_id=call_id, status="failed", error_info=error_info)
            is not None
        )

    @staticmethod
    async def bulk_log_executions(executions: list[dict[str, Any]]) -> list[ToolCallData]:
        """Log multiple executions in a single transaction."""
        db = await get_database()
        if db is None:
            logger.warning("Database not configured, cannot bulk log executions")
            return []

        tool_call_data_list = []

        for exec_data in executions:
            tool_call = ToolCallData(
                call_id=exec_data["call_id"],
                conversation_id=exec_data["conversation_id"],
                message_id=exec_data.get("message_id"),
                tool_name=exec_data["tool_name"],
                execution_type=ExecutionType(exec_data["execution_type"]),
                input_data=exec_data["input_data"],
                output_data=exec_data.get("output_data"),
                error_info=exec_data.get("error_info"),
                parent_call_id=exec_data.get("parent_call_id"),
                root_call_id=exec_data.get("root_call_id"),
                call_depth=exec_data.get("call_depth", 0),
                started_at=exec_data.get("started_at", datetime.utcnow()),
                completed_at=exec_data.get("completed_at"),
                duration_ms=exec_data.get("duration_ms"),
                status=exec_data.get("status", "completed"),
            )
            tool_call_data_list.append(tool_call)

        return await db.bulk_create_tool_calls(tool_call_data_list)

    @staticmethod
    async def get_active_executions(
        conversation_id: str | None = None,
    ) -> list[ToolCallData]:
        """Get currently running executions."""
        db = await get_database()
        if db is None:
            logger.debug("Database not configured, returning empty active executions list")
            return []

        if conversation_id:
            all_calls = await db.get_conversation_tool_calls(conversation_id, limit=1000)
            return [call for call in all_calls if call.status == "running"]
        else:
            # This would require a new database method to get all running executions
            # For now, return empty list
            return []

    @staticmethod
    async def cleanup_old_executions(days_old: int = 30) -> int:
        """Clean up old completed executions (placeholder for future implementation)."""
        # This would require additional database methods
        # For now, return 0
        logger.info(f"Cleanup of executions older than {days_old} days not implemented yet")
        return 0
