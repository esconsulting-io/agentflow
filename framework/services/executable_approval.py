"""Shared approval workflow for executable dispatch boundaries.

Tools and sub-agent delegation are dispatched by different runners, but the
approval-manager and event-stream contract should stay identical. This module
keeps that contract in one place while letting each caller provide its own
argument validation rules.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
import contextlib
from typing import Any, cast

from framework.cancellation import OperationCancelled
from framework.context.tool_context import (
    apply_tool_approval_policy,
    get_agent_name,
    get_user_id,
    has_approval_response_channel,
    is_interactive_client,
)
from framework.exceptions import ToolExecutionError
from framework.logging.enhanced_logger import get_logger
from framework.models.approval_models import ApprovalConfig, ApprovalRequest, ApprovalStatus
from framework.models.executable import Event, EventMetadata, EventType, ExecutionContext
from framework.security.redaction import redact_text, redact_value
from framework.services.approval_manager import get_approval_manager
from framework.services.execution_contract import (
    TERMINAL_OUTCOME_APPROVAL_DENIED,
    TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
    TERMINAL_OUTCOME_USER_STOPPED,
    execution_status_for_terminal_outcome,
    validate_terminal_outcome,
    validate_terminal_outcome_status,
)

logger = get_logger()
APPROVAL_PENDING_HEARTBEAT_SECONDS = 25


def _coerce_approval_status(status: Any) -> ApprovalStatus | None:
    if isinstance(status, ApprovalStatus):
        return status
    try:
        return ApprovalStatus(str(status))
    except (TypeError, ValueError):
        return None


def approval_terminal_payload_from_event(event: Event) -> dict[str, Any] | None:
    """Return the non-executed tool payload for terminal approval outcomes."""
    expected_outcomes = {
        EventType.APPROVAL_DENIED: TERMINAL_OUTCOME_APPROVAL_DENIED,
        EventType.APPROVAL_TIMEOUT: TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
        EventType.APPROVAL_CANCELLED: TERMINAL_OUTCOME_USER_STOPPED,
    }
    expected_outcome = expected_outcomes.get(event.type)
    if expected_outcome is None:
        return None
    content = event.content if isinstance(event.content, dict) else {}
    event_metadata = event.metadata.additional_data if event.metadata else {}
    raw_outcome = event_metadata.get("terminal_outcome")
    if raw_outcome is not None:
        if not isinstance(raw_outcome, str):
            raise ValueError("terminal_outcome must be a string")
        if validate_terminal_outcome(raw_outcome) != expected_outcome:
            raise ValueError(
                f"terminal_outcome {raw_outcome!r} does not match approval event type {event.type.value!r}"
            )
    raw_status = event_metadata.get("execution_status")
    if raw_status is not None:
        if not isinstance(raw_status, str):
            raise ValueError("execution_status must be a string")
        validate_terminal_outcome_status(expected_outcome, raw_status)
    result: dict[str, Any] = {
        "executed": False,
        "terminal_outcome": expected_outcome,
        "approval_request_id": content.get("id"),
        "tool_name": content.get("tool_name"),
    }
    for key in ("approver", "reason", "timeout"):
        if key in content:
            result[key] = content[key]
    return result


def approval_terminal_event_from_event(
    event: Event,
    *,
    call_id: str,
    parent_call_id: str | None,
    root_call_id: str | None,
    metadata: EventMetadata | None = None,
    seq: int | None = None,
) -> Event | None:
    """Return the terminal END event for an approval gate that did not execute."""
    result = approval_terminal_payload_from_event(event)
    if result is None:
        return None
    outcome = str(result["terminal_outcome"])
    return Event.end(
        call_id=call_id,
        result=result,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
        metadata=(metadata or event.metadata or EventMetadata(content_type="json"))
        .with_content_type("json")
        .with_terminal_outcome(outcome, execution_status=execution_status_for_terminal_outcome(outcome)),
        seq=seq,
    )


async def _await_approval_response(future: asyncio.Future[Any], context: ExecutionContext) -> Any:
    cancellation_token = context.cancellation_token
    if cancellation_token is None:
        return await future
    if cancellation_token.is_set():
        raise OperationCancelled(context.call_id)

    cancel_task = asyncio.create_task(cancellation_token.wait())
    try:
        done, _pending = await asyncio.wait({future, cancel_task}, return_when=asyncio.FIRST_COMPLETED)
        if future in done:
            return future.result()
        raise OperationCancelled(context.call_id)
    finally:
        cancel_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cancel_task


async def _wait_for_approval_escalation(mgr: Any, request_id: str, future: asyncio.Future[Any]) -> bool:
    wait_for_escalation = getattr(mgr, "wait_for_escalation", None)
    if callable(wait_for_escalation):
        wait_for_escalation_fn = cast(
            Callable[[str, asyncio.Future[Any]], Awaitable[bool]],
            wait_for_escalation,
        )
        return await wait_for_escalation_fn(request_id, future)

    while not future.done():
        try:
            request = await mgr.get_approval_request(request_id)
        except Exception as exc:  # noqa: BLE001 - escalation visibility must not break approval waiting
            logger.warning(f"Failed checking approval escalation state for {request_id}: {exc}")
            return False
        if request is not None and getattr(request, "escalated", False):
            return True
        await asyncio.sleep(0.1)
    return False


def _approval_metadata(
    display_metadata: dict[str, Any] | None,
    *,
    description: str,
) -> EventMetadata:
    metadata = display_metadata or {}
    return EventMetadata(
        icon=metadata.get("icon"),
        display_name=metadata.get("display_name"),
        description=description,
        content_type="approval",
        icon_color=metadata.get("icon_color"),
        animation_type=metadata.get("animation_type"),
        show_prompt_to_user=metadata.get("show_prompt_to_user", False),
        show_in_timeline=metadata.get("show_in_timeline", True),
        show_in_panel=metadata.get("show_in_panel", False),
        source_type=metadata.get("source_type"),
    )


def _approval_escalated_event(
    *,
    approval_request: ApprovalRequest,
    context: ExecutionContext,
    tool_name: str,
    timeout: int,
    display_metadata: dict[str, Any] | None,
    call_id: str,
    parent_call_id: str | None,
    root_call_id: str | None,
) -> Event:
    return Event(
        type=EventType.APPROVAL_ESCALATED,
        call_id=call_id,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
        content={
            "id": approval_request.id,
            "tool_name": tool_name,
            "timeout": timeout,
        },
        metadata=_approval_metadata(display_metadata, description="Approval escalated"),
        seq=context.next_seq(),
    )


def _approval_pending_event(
    *,
    approval_request: ApprovalRequest,
    context: ExecutionContext,
    tool_name: str,
    timeout: int,
    display_metadata: dict[str, Any] | None,
    call_id: str,
    parent_call_id: str | None,
    root_call_id: str | None,
) -> Event:
    return Event(
        type=EventType.APPROVAL_PENDING,
        call_id=call_id,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
        content={
            "id": approval_request.id,
            "tool_name": tool_name,
            "timeout": timeout,
        },
        metadata=_approval_metadata(display_metadata, description="Approval still pending"),
        seq=context.next_seq(),
    )


async def handle_executable_approval_workflow(
    *,
    tool_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    description: str | None,
    approval_config: ApprovalConfig | None,
    context: ExecutionContext,
    agent_name: str | None,
    display_metadata: dict[str, Any] | None = None,
    validate_modified_arguments: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    call_id: str | None = None,
    parent_call_id: str | None = None,
    root_call_id: str | None = None,
) -> AsyncIterator[Event]:
    """Gate an executable boundary with the standard approval events.

    ``arguments`` is mutated in place when an approver supplies modified
    arguments.
    """
    effective_config = apply_tool_approval_policy(tool_name, approval_config)
    if not (effective_config and effective_config.enabled):
        return

    event_call_id = call_id or context.call_id
    event_parent_call_id = parent_call_id if parent_call_id is not None else context.parent_call_id
    event_root_call_id = root_call_id if root_call_id is not None else context.root_call_id
    if not (is_interactive_client() or has_approval_response_channel()):
        raise ToolExecutionError(
            message=(
                f"Tool '{tool_name}' requires approval, but this run has no approval response channel. "
                "Retry from an interactive client, enable a durable approval channel, or configure an explicit "
                "tool approval policy for this run."
            ),
            tool_name=tool_name,
            inputs=redact_value(arguments),
            execution_id=event_call_id,
            is_retryable=False,
            error_type="APPROVAL_UNAVAILABLE",
            details={"tool_name": tool_name},
        )
    mgr = get_approval_manager()
    timeout = int(getattr(effective_config, "timeout_seconds", 300))
    requested_arguments = dict(arguments)
    approval_request = ApprovalRequest(
        tool_id=tool_id,
        tool_name=tool_name,
        arguments=requested_arguments,
        description=description,
        conversation_id=context.conversation_id,
        user_id=getattr(context, "user_id", None) or get_user_id(),
        agent_name=getattr(context, "agent_name", None) or agent_name or get_agent_name(),
        call_id=event_call_id,
        session_id=getattr(context, "session_id", None),
        timeout_seconds=timeout,
    )
    future = await mgr.register_pending_request(approval_request, effective_config)

    yield Event(
        type=EventType.APPROVAL_REQUIRED,
        call_id=event_call_id,
        parent_call_id=event_parent_call_id,
        root_call_id=event_root_call_id,
        content={
            "id": approval_request.id,
            "tool_id": tool_id,
            "tool_name": tool_name,
            "arguments": dict(requested_arguments),
            "timeout": timeout,
            "conversation_id": context.conversation_id,
            "call_id": event_call_id,
        },
        metadata=_approval_metadata(display_metadata, description="Waiting for approval..."),
        seq=context.next_seq(),
    )

    escalation_emitted = False
    escalation_task: asyncio.Task[bool] | None = None
    heartbeat_task: asyncio.Task[None] | None = None
    if effective_config.escalate_on_timeout:
        escalation_task = asyncio.create_task(_wait_for_approval_escalation(mgr, approval_request.id, future))
    try:
        response_task = asyncio.create_task(_await_approval_response(future, context))
        heartbeat_task = asyncio.create_task(asyncio.sleep(APPROVAL_PENDING_HEARTBEAT_SECONDS))
        wait_tasks: set[asyncio.Task[Any]] = {response_task}
        if escalation_task is not None:
            wait_tasks.add(escalation_task)
        wait_tasks.add(heartbeat_task)

        response = None
        while response is None:
            done, _pending = await asyncio.wait(wait_tasks, return_when=asyncio.FIRST_COMPLETED)
            if escalation_task is not None and escalation_task in done:
                wait_tasks.discard(escalation_task)
                if escalation_task.result():
                    escalation_emitted = True
                    yield _approval_escalated_event(
                        approval_request=approval_request,
                        context=context,
                        tool_name=tool_name,
                        timeout=timeout,
                        display_metadata=display_metadata,
                        call_id=event_call_id,
                        parent_call_id=event_parent_call_id,
                        root_call_id=event_root_call_id,
                    )
                escalation_task = None
            if response_task in done:
                response = response_task.result()
                continue
            if heartbeat_task in done:
                wait_tasks.discard(heartbeat_task)
                yield _approval_pending_event(
                    approval_request=approval_request,
                    context=context,
                    tool_name=tool_name,
                    timeout=timeout,
                    display_metadata=display_metadata,
                    call_id=event_call_id,
                    parent_call_id=event_parent_call_id,
                    root_call_id=event_root_call_id,
                )
                heartbeat_task = asyncio.create_task(asyncio.sleep(APPROVAL_PENDING_HEARTBEAT_SECONDS))
                wait_tasks.add(heartbeat_task)
    except (OperationCancelled, asyncio.CancelledError, GeneratorExit):
        with contextlib.suppress(Exception):
            await mgr.cancel_approval(
                approval_request.id,
                reason="Execution was cancelled while waiting for approval",
                canceller_id=approval_request.user_id or "system",
            )
        raise
    finally:
        if escalation_task is not None:
            escalation_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await escalation_task
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task
        cleanup_request = getattr(mgr, "cleanup_request", None)
        if callable(cleanup_request):
            cleanup_request_fn = cast(Callable[[str], Awaitable[Any]], cleanup_request)
            with contextlib.suppress(Exception):
                await cleanup_request_fn(approval_request.id)

    response_status = _coerce_approval_status(getattr(response, "status", None))
    if response is None:
        raise ToolExecutionError(
            message=redact_text(f"Approval waiter ended without a response for tool '{tool_name}'"),
            tool_name=tool_name,
            inputs=redact_value(arguments),
            execution_id=event_call_id,
            is_retryable=False,
            error_type="APPROVAL_INVALID_STATUS",
            details={"approval_request_id": approval_request.id, "status": "missing"},
        )
    if response_status == ApprovalStatus.DENIED:
        denial_reason = getattr(response, "reason", None)
        approver = getattr(response, "approver", "Unknown")
        yield Event(
            type=EventType.APPROVAL_DENIED,
            call_id=event_call_id,
            parent_call_id=event_parent_call_id,
            root_call_id=event_root_call_id,
            content={
                "id": approval_request.id,
                "tool_name": tool_name,
                "approver": approver,
                "reason": denial_reason,
            },
            metadata=_approval_metadata(display_metadata, description="Approval denied").with_terminal_outcome(
                TERMINAL_OUTCOME_APPROVAL_DENIED,
                execution_status="completed",
            ),
            seq=context.next_seq(),
        )
        return
    if response_status == ApprovalStatus.TIMEOUT:
        if getattr(response, "escalated", False) and not escalation_emitted:
            yield _approval_escalated_event(
                approval_request=approval_request,
                context=context,
                tool_name=tool_name,
                timeout=timeout,
                display_metadata=display_metadata,
                call_id=event_call_id,
                parent_call_id=event_parent_call_id,
                root_call_id=event_root_call_id,
            )
        yield Event(
            type=EventType.APPROVAL_TIMEOUT,
            call_id=event_call_id,
            parent_call_id=event_parent_call_id,
            root_call_id=event_root_call_id,
            content={"id": approval_request.id, "tool_name": tool_name, "timeout": timeout},
            metadata=_approval_metadata(display_metadata, description="Approval timed out").with_terminal_outcome(
                TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
                execution_status="completed",
            ),
            seq=context.next_seq(),
        )
        return
    if response_status == ApprovalStatus.CANCELLED:
        reason = getattr(response, "reason", None) or "Approval request was cancelled"
        yield Event(
            type=EventType.APPROVAL_CANCELLED,
            call_id=event_call_id,
            parent_call_id=event_parent_call_id,
            root_call_id=event_root_call_id,
            content={"id": approval_request.id, "tool_name": tool_name, "reason": reason},
            metadata=_approval_metadata(display_metadata, description="Approval cancelled").with_terminal_outcome(
                TERMINAL_OUTCOME_USER_STOPPED,
                execution_status="cancelled",
            ),
            seq=context.next_seq(),
        )
        return
    if response_status == ApprovalStatus.ORPHANED:
        reason = getattr(response, "reason", None) or "Approval request is orphaned"
        raise ToolExecutionError(
            message=redact_text(f"Approval orphaned for tool '{tool_name}': {reason}"),
            tool_name=tool_name,
            inputs=redact_value(arguments),
            execution_id=event_call_id,
            is_retryable=False,
            error_type="APPROVAL_ORPHANED",
            details={"approval_request_id": approval_request.id, "reason": reason},
        )
    if response_status != ApprovalStatus.APPROVED:
        status_label = getattr(response, "status", None)
        raise ToolExecutionError(
            message=redact_text(f"Approval did not resolve to an executable status for tool '{tool_name}'"),
            tool_name=tool_name,
            inputs=redact_value(arguments),
            execution_id=event_call_id,
            is_retryable=False,
            error_type="APPROVAL_INVALID_STATUS",
            details={"approval_request_id": approval_request.id, "status": str(status_label)},
        )

    modified_arguments = getattr(response, "modified_arguments", None)
    if modified_arguments is not None:
        if not isinstance(modified_arguments, dict):
            raise ToolExecutionError(
                message=redact_text(f"Approved argument changes for tool '{tool_name}' must be an object"),
                tool_name=tool_name,
                inputs=redact_value(modified_arguments),
                execution_id=event_call_id,
                is_retryable=False,
                error_type="APPROVAL_ARGUMENT_VALIDATION",
                details={"approval_request_id": approval_request.id},
            )
        updated_args = dict(modified_arguments)
        if validate_modified_arguments is not None:
            updated_args = validate_modified_arguments(updated_args)
        arguments.clear()
        arguments.update(updated_args)

    yield Event(
        type=EventType.APPROVAL_APPROVED,
        call_id=event_call_id,
        parent_call_id=event_parent_call_id,
        root_call_id=event_root_call_id,
        content={
            "id": approval_request.id,
            "tool_name": tool_name,
            "approver": getattr(response, "approver", "System"),
            "modified_arguments": modified_arguments,
        },
        metadata=_approval_metadata(display_metadata, description="Approval granted"),
        seq=context.next_seq(),
    )
