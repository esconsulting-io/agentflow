"""
Execution service for managing tool calls, agent executions, and metrics.
"""

import uuid
from typing import Any

from framework.database.base import (
    EXECUTION_REQUEST_PART_TYPES,
    ConversationPartData,
    ExecutionMetricData,
    is_execution_request_part_type,
    response_part_type_for_request,
)
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import ExecutionType
from framework.models.executable import ExecutionContext, ExecutionMetrics
from framework.utils.datetime_utils import utc_now_naive

logger = get_logger()


def _build_execution_response_part_id(call_id: str) -> str:
    return f"{call_id}__response"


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
                logger.warning(
                    "Missing primary custom metrics for call_id=%s: %s — metric row will be persisted without them",
                    call_id,
                    missing_keys,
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
        status: str = "running",
    ) -> ConversationPartData:
        """Write an execution request row to conversation_parts with the supplied status."""
        if part_type not in EXECUTION_REQUEST_PART_TYPES:
            raise ValueError(f"Unsupported execution request part_type: {part_type}")
        db = await get_database()
        return await db.create_conversation_part(
            ConversationPartData(
                part_id=call_id,
                conversation_id=conversation_id,
                part_type=part_type,
                seq=seq,
                call_id=call_id,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id or call_id,
                tool_name=tool_name,
                input_data=input_data,
                status=status,
                display_metadata=display_metadata,
                started_at=utc_now_naive(),
            )
        )

    @staticmethod
    async def update_execution_part_status(
        part_id: str,
        status: str,
    ) -> ConversationPartData | None:
        """Update only the lifecycle status for an existing execution part."""
        db = await get_database()
        return await db.update_conversation_part(part_id, {"status": status})

    @staticmethod
    async def complete_execution_part(
        part_id: str,
        output_data: dict[str, Any] | None = None,
        error_info: dict[str, Any] | None = None,
        status: str = "completed",
        seq: int | None = None,
        extra_metadata: dict[str, Any] | None = None,
    ) -> ConversationPartData | None:
        """Finalize an execution request row and persist a terminal response row."""
        db = await get_database()
        completed_at = utc_now_naive()

        # Read the request row to compute duration and derive the response row shape.
        parts = await db.get_parts_by_call_id(part_id)
        original = next((p for p in parts if p.part_id == part_id), None)
        if original is None:
            return None
        if not is_execution_request_part_type(original.part_type):
            raise ValueError(f"Execution completion requires a request row, got part_type={original.part_type!r}")

        duration_ms = None
        if original.started_at:
            duration_ms = int((completed_at - original.started_at).total_seconds() * 1000)

        response_part_id = _build_execution_response_part_id(part_id)
        response_part_type = response_part_type_for_request(original.part_type)
        response_seq = seq if isinstance(seq, int) else original.seq

        await db.update_conversation_part(
            part_id,
            {
                "status": status,
                "completed_at": completed_at,
                "duration_ms": duration_ms,
            },
        )

        response_updates: dict[str, Any] = {
            "seq": response_seq,
            "output_data": output_data,
            "error_info": error_info,
            "status": status,
            "completed_at": completed_at,
            "duration_ms": duration_ms,
        }
        if extra_metadata is not None:
            response_updates["extra_metadata"] = extra_metadata

        existing_response = next((p for p in parts if p.part_id == response_part_id), None)
        if existing_response is not None:
            return await db.update_conversation_part(response_part_id, response_updates)

        return await db.create_conversation_part(
            ConversationPartData(
                part_id=response_part_id,
                conversation_id=original.conversation_id,
                part_type=response_part_type,
                seq=response_seq,
                call_id=original.call_id,
                parent_call_id=original.parent_call_id,
                root_call_id=original.root_call_id,
                tool_name=original.tool_name,
                output_data=output_data,
                error_info=error_info,
                status=status,
                extra_metadata=extra_metadata,
                started_at=completed_at,
                completed_at=completed_at,
                duration_ms=duration_ms,
            )
        )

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
        return await db.create_conversation_part(
            ConversationPartData(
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
            )
        )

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
        return await db.create_conversation_part(
            ConversationPartData(
                part_id=part_id,
                conversation_id=conversation_id,
                part_type="user",
                seq=seq,
                content=content,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                started_at=utc_now_naive(),
            )
        )
