"""
Batch job processor.

Handles background processing of batch jobs submitted via the API.
"""
from __future__ import annotations
import contextlib
from typing import TYPE_CHECKING, Any

from framework.batch.job_store import (
    get_status,
    mark_cancelled,
    mark_completed,
    mark_failed,
    mark_processing,
    save_results,
)
from framework.cancellation import OperationCancelled, deregister_call, register_call
from framework.models.enums import MessageRole
from framework.models.executable import Event, EventType
from framework.services.conversation_service import ConversationService
from framework.services.execution_service import ExecutionService
from framework.llm.task_executor import execute_operation
from framework.logging.enhanced_logger import get_logger
from framework.utils.kwargs_utils import build_call_id

if TYPE_CHECKING:
    from app.endpoints.completions import CompletionRequest

logger = get_logger()
_APPROVAL_EVENT_TYPES: set[EventType] = {
    EventType.APPROVAL_REQUIRED,
    EventType.APPROVAL_PENDING,
    EventType.APPROVAL_APPROVED,
    EventType.APPROVAL_DENIED,
    EventType.APPROVAL_MODIFIED,
    EventType.APPROVAL_TIMEOUT,
    EventType.APPROVAL_BYPASSED,
    EventType.APPROVAL_ESCALATED,
}


async def process_batch_job(
    job_id: str,
    request_payload: dict[str, Any],
    tenant_id: str | None,
) -> None:
    """
    Process a batch job in the background.
    
    Args:
        job_id: Unique job identifier
        request_payload: Serialized CompletionRequest
        tenant_id: Tenant identifier for multi-tenancy
    """
    started = await mark_processing(job_id)
    if not started:
        logger.info(
            "Skipping batch job processing because job is not queued",
            extra={"job_id": job_id, "tenant_id": tenant_id},
        )
        return
    batch_call_id = f"batch_{job_id}"
    cancellation_token = await register_call(batch_call_id)

    try:
        # Import inside function to avoid circular import
        from app.endpoints.completions import CompletionRequest

        request = CompletionRequest.model_validate(request_payload)
        config = request.to_config()
        results = await execute_operation(
            config,
            tenant_id=tenant_id,
            cancellation_token=cancellation_token,
        )
        
        # Format results for storage
        formatted = [
            {
                "index": record["index"],
                "success": record["success"],
                "result": record["result"],
                "error": record["error"],
            }
            for record in results
        ]
        
        await save_results(job_id, formatted)
        completed = await mark_completed(job_id)
        if not completed:
            current = await get_status(job_id)
            if current and current.get("status") == "cancelled":
                logger.info(
                    "Batch job completed work but remains cancelled by user request",
                    extra={"job_id": job_id, "tenant_id": tenant_id},
                )
                return
        
        logger.info(f"Batch job {job_id} completed successfully", extra={
            "job_id": job_id,
            "tenant_id": tenant_id,
            "total_items": len(formatted),
            "successful_items": sum(1 for r in formatted if r["success"]),
        })
    except OperationCancelled:
        await mark_cancelled(job_id, "Operation cancelled by user request")
        logger.info(
            f"Batch job {job_id} cancelled",
            extra={"job_id": job_id, "tenant_id": tenant_id},
        )
    except Exception as exc:
        logger.error(f"Batch job {job_id} failed: {exc}", exc_info=True, extra={
            "job_id": job_id,
            "tenant_id": tenant_id,
            "error": str(exc),
        })
        await mark_failed(job_id, str(exc))
    finally:
        await deregister_call(batch_call_id)


def _coerce_output_data(result: Any) -> dict[str, Any] | None:
    if isinstance(result, dict):
        return result
    if isinstance(result, str):
        return {"result": result, "type": "string"}
    if result is not None:
        return {"result": str(result), "type": "other"}
    return None


def _is_cancelled_result(result: Any) -> bool:
    return (
        isinstance(result, dict)
        and str(result.get("error_type") or "") == "OperationCancelled"
    )


async def _trigger_main_agent_background_followup(
    *,
    job_id: str,
    conversation_id: str,
    role: str,
    tool_name: str,
    tool_call_id: str,
    success: bool,
    result: Any,
) -> None:
    """
    Trigger a root-level main-agent turn when a background task finishes.

    The completion payload is already persisted on the tool/sub-agent execution part.
    This follow-up asks the main agent to produce the user-facing update, avoiding
    direct raw-output injection into the timeline.
    """
    conversation = await ConversationService.get_conversation(conversation_id)
    if not conversation or not conversation.agent_id:
        raise ValueError(
            f"Conversation '{conversation_id}' is missing an agent_id required for background follow-up."
        )

    from framework.agents.agent import Agent
    from framework.agents.agent_factory import AgentFactory

    agent = await AgentFactory.create_from_db(conversation.agent_id)
    history = await Agent._rebuild_llm_history_from_parts(conversation_id, parent_call_id=None)

    status = "completed" if success else ("cancelled" if _is_cancelled_result(result) else "failed")
    followup_prompt = (
        f"A non-blocking {role} call you initiated has finished.\n"
        f"- name: {tool_name}\n"
        f"- call_id: {tool_call_id}\n"
        f"- task_id: {job_id}\n"
        f"- status: {status}\n\n"
        "The tool/sub-agent output is already in conversation history. "
        "Respond to the user with a concise, helpful update and any clear next step. "
        "Do not dump raw JSON."
    )
    history.append({"role": MessageRole.USER, "content": followup_prompt})

    initial_seq = await ConversationService.reserve_seq_block(conversation_id, block_size=2)
    await ConversationService.add_user_message_part(
        conversation_id=conversation_id,
        content=followup_prompt,
        seq=initial_seq,
        part_id=f"msg_bg_{job_id}",
    )
    initial_seq += 1
    call_id = build_call_id("agent_bg_followup")
    event_stream = agent.run(
        input=followup_prompt,
        stream=False,
        verbose=False,
        call_id=call_id,
        conversation_id=conversation_id,
        message_id=f"msg_bg_{job_id}",
        conversation_history=history,
        initial_seq=initial_seq,
        selected_tools=[],
        enable_retrieval=False,
        enable_planning=False,
        enable_reflection=False,
    )
    async for _event in event_stream:
        pass


async def _persist_background_approval_event(
    *,
    conversation_id: str,
    root_call_id: str | None,
    event: Event,
) -> None:
    if event.type not in _APPROVAL_EVENT_TYPES:
        return
    approval_seq = await ConversationService.reserve_seq_block(conversation_id, block_size=1)
    approval_payload = event.content if isinstance(event.content, dict) else {"value": event.content}
    await ExecutionService.record_text_segment(
        conversation_id=conversation_id,
        call_id=event.call_id,
        parent_call_id=event.call_id,
        root_call_id=root_call_id,
        content="",
        seq=approval_seq,
        extra_metadata={
            "approval_event_type": event.type.value,
            "approval_payload": approval_payload,
            "background": True,
        },
        part_id=f"bg_appr_{event.call_id}_{approval_seq}",
    )


async def process_sub_agent_job(
    job_id: str,
    *,
    sub_agent: Any,
    raw_args: str,
    tool_call_id: str,
    tool_name: str,
    conversation_id: str | None,
    message_id: str | None,
    parent_call_id: str,
    root_call_id: str | None,
    scoped_history: list[dict[str, Any]],
    initial_seq: int | None = None,
    model_override: str | None = None,
    temperature_override: float | None = None,
    request_context: dict[str, Any] | None = None,
) -> None:
    """Execute a queued background sub-agent job and persist terminal state."""
    background_result: Any = None
    success = False
    started = await mark_processing(job_id)
    if not started:
        logger.info(
            "Skipping background sub-agent job because job is not queued",
            extra={"job_id": job_id, "tool_call_id": tool_call_id},
        )
        return
    try:
        runner = sub_agent.run(
            input=raw_args,
            call_id=tool_call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            stream=False,
            verbose=False,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=scoped_history,
            initial_seq=initial_seq,
            model_override=model_override,
            temperature_override=temperature_override,
            request_context=request_context,
        )
        async for event in runner:
            if conversation_id and event.type in _APPROVAL_EVENT_TYPES:
                try:
                    await _persist_background_approval_event(
                        conversation_id=conversation_id,
                        root_call_id=root_call_id,
                        event=event,
                    )
                except Exception as exc:
                    logger.error(
                        "Failed to persist background sub-agent approval event",
                        extra={"job_id": job_id, "event_type": event.type.value, "error": str(exc)},
                    )
            if event.type == EventType.END and isinstance(event.content, dict):
                background_result = event.content.get("result")
            elif event.type == EventType.ERROR:
                background_result = event.content

        is_error_result = isinstance(background_result, dict) and "error_message" in background_result
        success = not is_error_result
        await save_results(
            job_id,
            [
                {
                    "index": 0,
                    "success": success,
                    "result": background_result,
                    "error": None if success else str(background_result),
                }
            ],
        )
    except Exception as exc:
        background_result = {
            "error_message": str(exc),
            "error_type": type(exc).__name__,
        }
        with contextlib.suppress(Exception):
            await save_results(
                job_id,
                [{"index": 0, "success": False, "result": None, "error": str(exc)}],
            )
    finally:
        output_data = _coerce_output_data(background_result)
        is_cancelled = _is_cancelled_result(background_result)
        if success:
            try:
                await mark_completed(job_id)
            except Exception as exc:
                logger.error("Failed to mark background job completed", extra={"job_id": job_id, "error": str(exc)})
        else:
            try:
                if is_cancelled:
                    await mark_cancelled(job_id, "Operation cancelled by user request")
                else:
                    await mark_failed(job_id, str(background_result))
            except Exception as exc:
                logger.error("Failed to mark background job failed", extra={"job_id": job_id, "error": str(exc)})
        try:
            await ExecutionService.complete_execution_part(
                part_id=tool_call_id,
                output_data=output_data,
                error_info=None if (success or is_cancelled) else output_data,
                status="completed" if success else ("cancelled" if is_cancelled else "failed"),
            )
        except Exception as exc:
            logger.error(
                "Failed to complete execution part for background sub-agent job",
                extra={"job_id": job_id, "tool_call_id": tool_call_id, "error": str(exc)},
            )
        if conversation_id:
            try:
                await _trigger_main_agent_background_followup(
                    job_id=job_id,
                    conversation_id=conversation_id,
                    role="sub-agent",
                    tool_name=tool_name,
                    tool_call_id=tool_call_id,
                    success=success,
                    result=background_result,
                )
            except Exception as exc:
                logger.error(
                    "Failed to trigger background sub-agent follow-up",
                    extra={"job_id": job_id, "conversation_id": conversation_id, "error": str(exc)},
                )


async def process_tool_job(
    job_id: str,
    *,
    tool_obj: Any,
    raw_args: str,
    tool_call_id: str,
    tool_name: str,
    conversation_id: str | None,
    message_id: str | None,
    parent_call_id: str,
    root_call_id: str | None,
    request_context: dict[str, Any] | None = None,
) -> None:
    """Execute a queued background tool job and persist terminal state."""
    background_result: Any = None
    success = False
    started = await mark_processing(job_id)
    if not started:
        logger.info(
            "Skipping background tool job because job is not queued",
            extra={"job_id": job_id, "tool_call_id": tool_call_id},
        )
        return
    try:
        runner = tool_obj.run(
            input=raw_args,
            call_id=tool_call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            stream=False,
            verbose=False,
            conversation_id=conversation_id,
            message_id=message_id,
            request_context=request_context,
        )
        async for event in runner:
            if conversation_id and event.type in _APPROVAL_EVENT_TYPES:
                try:
                    await _persist_background_approval_event(
                        conversation_id=conversation_id,
                        root_call_id=root_call_id,
                        event=event,
                    )
                except Exception as exc:
                    logger.error(
                        "Failed to persist background tool approval event",
                        extra={"job_id": job_id, "event_type": event.type.value, "error": str(exc)},
                    )
            if event.type == EventType.END and isinstance(event.content, dict):
                background_result = event.content.get("result")
            elif event.type == EventType.ERROR:
                background_result = event.content

        is_error_result = isinstance(background_result, dict) and "error_message" in background_result
        success = not is_error_result
        await save_results(
            job_id,
            [
                {
                    "index": 0,
                    "success": success,
                    "result": background_result,
                    "error": None if success else str(background_result),
                }
            ],
        )
    except Exception as exc:
        background_result = {
            "error_message": str(exc),
            "error_type": type(exc).__name__,
        }
        with contextlib.suppress(Exception):
            await save_results(
                job_id,
                [{"index": 0, "success": False, "result": None, "error": str(exc)}],
            )
    finally:
        output_data = _coerce_output_data(background_result)
        is_cancelled = _is_cancelled_result(background_result)
        if success:
            try:
                await mark_completed(job_id)
            except Exception as exc:
                logger.error("Failed to mark background tool job completed", extra={"job_id": job_id, "error": str(exc)})
        else:
            try:
                if is_cancelled:
                    await mark_cancelled(job_id, "Operation cancelled by user request")
                else:
                    await mark_failed(job_id, str(background_result))
            except Exception as exc:
                logger.error("Failed to mark background tool job failed", extra={"job_id": job_id, "error": str(exc)})
        try:
            await ExecutionService.complete_execution_part(
                part_id=tool_call_id,
                output_data=output_data,
                error_info=None if (success or is_cancelled) else output_data,
                status="completed" if success else ("cancelled" if is_cancelled else "failed"),
            )
        except Exception as exc:
            logger.error(
                "Failed to complete execution part for background tool job",
                extra={"job_id": job_id, "tool_call_id": tool_call_id, "error": str(exc)},
            )
        if conversation_id:
            try:
                await _trigger_main_agent_background_followup(
                    job_id=job_id,
                    conversation_id=conversation_id,
                    role="tool",
                    tool_name=tool_name,
                    tool_call_id=tool_call_id,
                    success=success,
                    result=background_result,
                )
            except Exception as exc:
                logger.error(
                    "Failed to trigger background tool follow-up",
                    extra={"job_id": job_id, "conversation_id": conversation_id, "error": str(exc)},
                )


__all__ = ["process_batch_job", "process_sub_agent_job", "process_tool_job"]

