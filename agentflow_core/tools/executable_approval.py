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
from dataclasses import dataclass, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any

from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.artifacts.json_contract import json_values_equal
from agentflow_core.cancellation import OperationCancelled, await_with_cancellation
from agentflow_core.config.settings import settings
from agentflow_core.context.tool_context import approval_can_reach_approver, get_user_id
from agentflow_core.database.connection import get_current_tenant
from agentflow_core.database.job_control import job_claim
from agentflow_core.database.job_control.root_turn_authority import current_root_turn
from agentflow_core.exceptions import ToolExecutionError
from agentflow_core.execution.approval_dispatch import ApprovalDispatchParked
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution_contract import (
    TERMINAL_OUTCOME_APPROVAL_DENIED,
    TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
    TERMINAL_OUTCOME_USER_STOPPED,
    build_execution_part_id,
    execution_status_for_terminal_outcome,
    validate_terminal_outcome,
    validate_terminal_outcome_status,
)
from agentflow_core.models.approval_models import (
    ApprovalOrphanedError,
    ApprovalRequest,
    ApprovalResponse,
    ApprovalStatus,
    ToolApprovalEvidence,
)
from agentflow_core.models.executable import Event, EventMetadata, EventType, ExecutionContext
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.usage_context import get_agent_name
from agentflow_core.security.redaction import exception_log_data, redact_text, redact_value
from agentflow_core.tools.approval_dispatch_waits import prepare_dispatch_approval
from agentflow_core.tools.approval_manager import DurableDispatchApproval, get_approval_manager
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.json_types import JsonObject

if TYPE_CHECKING:
    from agentflow_core.tools.execution_safety import ConfirmationOutcome

logger = get_logger()
APPROVAL_PENDING_HEARTBEAT_SECONDS = 25


def _approval_orphaned_tool_error(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    execution_id: str,
    approval_request_id: str,
    reason: str,
) -> ToolExecutionError:
    return ToolExecutionError(
        message=redact_text(f"Approval orphaned for tool '{tool_name}': {reason}"),
        tool_name=tool_name,
        inputs=redact_value(arguments),
        execution_id=execution_id,
        is_retryable=False,
        error_type="APPROVAL_ORPHANED",
        details={"approval_request_id": approval_request_id, "reason": reason},
    )


def approval_terminal_payload_from_event(event: Event) -> JsonObject | None:
    """Return the non-executed tool payload for terminal approval outcomes."""
    expected_outcomes = {
        EventType.APPROVAL_DENIED: TERMINAL_OUTCOME_APPROVAL_DENIED,
        EventType.APPROVAL_TIMEOUT: TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
        EventType.APPROVAL_CANCELLED: TERMINAL_OUTCOME_USER_STOPPED,
    }
    expected_outcome = expected_outcomes.get(event.type)
    if expected_outcome is None:
        return None
    content = event.interaction_content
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


def safety_confirmation_outcome(approval_terminal_payload: JsonObject | None) -> ConfirmationOutcome:
    """How the user answered a safety confirmation: approved unless the approval gate ended the call."""
    if approval_terminal_payload is None:
        return "approved"
    outcomes: dict[object, ConfirmationOutcome] = {
        TERMINAL_OUTCOME_APPROVAL_DENIED: "denied",
        TERMINAL_OUTCOME_APPROVAL_TIMEOUT: "timed_out",
        TERMINAL_OUTCOME_USER_STOPPED: "cancelled",
    }
    return outcomes[approval_terminal_payload["terminal_outcome"]]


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


async def _await_approval_response(
    future: asyncio.Future[ApprovalResponse],
    context: ExecutionContext,
) -> ApprovalResponse:
    cancellation_token = context.cancellation_token
    if cancellation_token is None:
        return await future
    return await await_with_cancellation(
        asyncio.shield(future),
        cancellation_token=cancellation_token,
        call_id=context.call_id,
    )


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
    timeout: int | None,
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
    timeout: int | None,
    display_metadata: dict[str, Any] | None,
    call_id: str,
    parent_call_id: str | None,
    root_call_id: str | None,
    escalated: bool,
) -> Event:
    content: dict[str, Any] = {
        "id": approval_request.id,
        "tool_name": tool_name,
        "timeout": timeout,
    }
    if escalated:
        content["escalated"] = True
    return Event(
        type=EventType.APPROVAL_PENDING,
        call_id=call_id,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
        content=content,
        metadata=_approval_metadata(display_metadata, description="Approval still pending"),
        seq=context.next_seq(),
    )


async def _restamp_execution_start_after_approval(
    *,
    context: ExecutionContext,
    call_id: str,
    approval_requested_at: datetime,
) -> None:
    """Move the gated execution row's start from dispatch to approval resolution.

    Persistence is a projection of the run, so a failure here is recorded and
    swallowed. The gate sits between the approver's answer and the terminal
    approval event, so an exception escaping this call would abandon the
    generator and drop the approval/denial the caller is waiting on — losing
    the decision entirely to fix a timestamp. The driver layer also raises
    outside SQLAlchemy's wrapping (a bad tenant surfaces a raw
    ``asyncpg.InvalidCatalogNameError``), so the catch is deliberately broad
    and always logged.
    """
    if not context.conversation_id:
        return
    try:
        await ExecutionService.begin_approved_execution_part(
            build_execution_part_id(context.conversation_id, call_id),
            started_at=utc_now_aware(),
            approval_requested_at=approval_requested_at,
        )
    except Exception as e:  # noqa: BLE001 — a trace-row correction must never break an approval gate
        logger.warning(
            "Failed to restamp execution start after approval",
            data={"call_id": call_id, "conversation_id": context.conversation_id, **exception_log_data(e)},
            event="execution.approval_restamp_failed",
            exc_info=True,
        )


def _validated_approval_config(
    approval_config: ApprovalConfig, *, unattended: bool, approval_preview: dict[str, Any] | None
) -> ApprovalConfig:
    if type(unattended) is not bool:
        raise TypeError("unattended must be a boolean")
    if unattended and approval_config.timeout_seconds is None:
        approval_config = approval_config.model_copy(
            update={"timeout_seconds": settings.UNATTENDED_APPROVAL_TIMEOUT_SECONDS}
        )
    if approval_preview is not None and (
        type(approval_preview) is not dict or any(type(key) is not str for key in approval_preview)
    ):
        raise TypeError("approval_preview must be a string-keyed JSON object")
    return approval_config


def _approval_tool_error(
    *, tool_name: str, arguments: dict[str, Any], execution_id: str, message: str, error_type: str
) -> ToolExecutionError:
    return ToolExecutionError(
        message=message,
        tool_name=tool_name,
        inputs=redact_value(arguments),
        execution_id=execution_id,
        is_retryable=False,
        error_type=error_type,
    )


def _snapshot_approval_server_evidence(
    approval_server_evidence: dict[str, Any] | None,
    *,
    context: ExecutionContext,
    tool_name: str,
    arguments: dict[str, Any],
    requested_arguments: dict[str, Any],
    event_call_id: str,
) -> ToolApprovalEvidence | None:
    if approval_server_evidence is None:
        return None
    # Snapshot before waiting. Neither approver edits nor caller-owned nested
    # dictionaries may replace the evidence that produced this card.
    tenant = get_current_tenant()
    actor_id = context.user_id or get_user_id()
    conversation_id = context.conversation_id
    if not tenant or not actor_id or not conversation_id:
        raise _approval_tool_error(
            tool_name=tool_name,
            arguments=arguments,
            execution_id=event_call_id,
            message="Approval evidence requires an authenticated tenant, actor and conversation.",
            error_type="APPROVAL_EVIDENCE_INVALID",
        )
    return ToolApprovalEvidence(
        tenant=tenant,
        actor_id=actor_id,
        conversation_id=conversation_id,
        call_id=event_call_id,
        tool_name=tool_name,
        arguments=requested_arguments,
        value=approval_server_evidence,
    )


def _durable_approval_required() -> bool:

    claim = job_claim.current_job_claim()
    return (
        settings.AGENTFLOW_DURABLE_FOREGROUND_APPROVALS_ENABLED and claim is None and current_root_turn() is not None
    ) or (
        claim is not None
        and (
            settings.AGENTFLOW_DURABLE_BACKGROUND_APPROVALS_ENABLED
            or claim.approval_wait_id is not None
            or claim.operation in {"foreground_approval", "foreground_continuation"}
        )
    )


async def _register_approval_request(
    approval_request: ApprovalRequest,
    *,
    approval_config: ApprovalConfig,
    context: ExecutionContext,
    mgr: Any,
    tool_name: str,
    arguments: dict[str, Any],
    requested_arguments: dict[str, Any],
    event_call_id: str,
) -> tuple[DurableDispatchApproval | None, ApprovalRequest, asyncio.Future[ApprovalResponse]]:
    """Persist a durable dispatch wait or register an in-process one; returns (durable, request, future)."""

    durable_required = _durable_approval_required()

    def unsupported_durable_approval() -> ToolExecutionError:
        return _approval_tool_error(
            tool_name=tool_name,
            arguments=arguments,
            execution_id=event_call_id,
            message="This action cannot pause safely for approval in this execution mode.",
            error_type="DURABLE_APPROVAL_UNSUPPORTED",
        )

    if durable_required and approval_config.escalate_on_timeout:
        raise unsupported_durable_approval()
    durable = await prepare_dispatch_approval(
        approval_request, context=context, escalate_on_timeout=approval_config.escalate_on_timeout
    )
    if durable is not None:
        future: asyncio.Future[ApprovalResponse] = asyncio.get_running_loop().create_future()
        if durable.response is not None:
            future.set_result(durable.response)
        return durable, durable.request, future
    if durable_required:
        raise unsupported_durable_approval()
    try:
        future = await mgr.register_pending_request(
            approval_request,
            escalate_on_timeout=approval_config.escalate_on_timeout,
        )
    except ApprovalOrphanedError as exc:
        raise _approval_orphaned_tool_error(
            tool_name=tool_name,
            arguments=requested_arguments,
            execution_id=event_call_id,
            approval_request_id=approval_request.id,
            reason=str(exc),
        ) from exc
    return None, approval_request, future


@dataclass
class _ApprovalGate:
    """One registered approval request with the call coordinates every one of its events carries."""

    mgr: Any
    context: ExecutionContext
    tool_name: str
    display_metadata: dict[str, Any] | None
    call_id: str
    parent_call_id: str | None
    root_call_id: str | None
    arguments: dict[str, Any]
    requested_arguments: dict[str, Any]
    approval_request: ApprovalRequest
    durable: DurableDispatchApproval | None
    future: asyncio.Future[ApprovalResponse]
    timeout: int | None
    server_evidence: ToolApprovalEvidence | None

    def event(self, event_type: EventType, content: dict[str, Any], metadata: EventMetadata) -> Event:
        return Event(
            type=event_type,
            call_id=self.call_id,
            parent_call_id=self.parent_call_id,
            root_call_id=self.root_call_id,
            content=content,
            metadata=metadata,
            seq=self.context.next_seq(),
        )

    def metadata(self, description: str) -> EventMetadata:
        return _approval_metadata(self.display_metadata, description=description)

    def required_event(
        self, *, tool_id: str, approval_preview: dict[str, Any] | None, execution_safety: dict[str, Any] | None
    ) -> Event:
        waiting_metadata = self.metadata("Waiting for approval...")
        if self.durable is not None and self.durable.protocol == "foreground_v1":
            waiting_metadata = replace(waiting_metadata, additional_data={"approval_wait_protocol": "foreground_v1"})
        return self.event(
            EventType.APPROVAL_REQUIRED,
            {
                "id": self.approval_request.id,
                "tool_id": tool_id,
                "tool_name": self.tool_name,
                "arguments": dict(self.requested_arguments),
                "arguments_editable": self.approval_request.arguments_editable,
                "timeout": self.timeout,
                "conversation_id": self.context.conversation_id,
                "call_id": self.call_id,
                **({"approval_preview": approval_preview} if approval_preview is not None else {}),
                **({"execution_safety": execution_safety} if execution_safety is not None else {}),
            },
            waiting_metadata,
        )

    def escalated_event(self) -> Event:
        return _approval_escalated_event(
            approval_request=self.approval_request,
            context=self.context,
            tool_name=self.tool_name,
            timeout=self.timeout,
            display_metadata=self.display_metadata,
            call_id=self.call_id,
            parent_call_id=self.parent_call_id,
            root_call_id=self.root_call_id,
        )

    def pending_event(self, *, escalated: bool) -> Event:
        return _approval_pending_event(
            approval_request=self.approval_request,
            context=self.context,
            tool_name=self.tool_name,
            timeout=self.timeout,
            display_metadata=self.display_metadata,
            call_id=self.call_id,
            parent_call_id=self.parent_call_id,
            root_call_id=self.root_call_id,
            escalated=escalated,
        )

    async def cancel(self) -> None:
        with contextlib.suppress(Exception):
            await self.mgr.cancel_approval(
                self.approval_request.id,
                reason="Execution was cancelled while waiting for approval",
                canceller_id=self.approval_request.user_id or "system",
            )

    async def release(
        self,
        escalation_task: asyncio.Task[bool] | None,
        heartbeat_task: asyncio.Task[None] | None,
        response_task: asyncio.Task[ApprovalResponse] | None,
    ) -> None:
        """Cancel and drain the wait's own tasks, then drop an in-process request."""
        if escalation_task is not None:
            escalation_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await escalation_task
        if heartbeat_task is not None:
            heartbeat_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat_task
        if response_task is not None and not response_task.done():
            response_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await response_task
        if self.durable is None:
            with contextlib.suppress(Exception):
                await self.mgr.cleanup_request(self.approval_request.id)

    def unapproved_terminal_event(self, response: ApprovalResponse) -> Event | None:
        """The terminal event for a denied, expired or cancelled approval; raises for orphaned or unknown status."""
        approval_id, tool_name = self.approval_request.id, self.tool_name
        if response.status == ApprovalStatus.DENIED:
            return self.event(
                EventType.APPROVAL_DENIED,
                {"id": approval_id, "tool_name": tool_name, "approver": response.approver, "reason": response.reason},
                self.metadata("Approval denied").with_terminal_outcome(
                    TERMINAL_OUTCOME_APPROVAL_DENIED,
                    execution_status="completed",
                ),
            )
        if response.status == ApprovalStatus.TIMEOUT:
            return self.event(
                EventType.APPROVAL_TIMEOUT,
                {"id": approval_id, "tool_name": tool_name, "timeout": self.timeout},
                self.metadata("Approval timed out").with_terminal_outcome(
                    TERMINAL_OUTCOME_APPROVAL_TIMEOUT,
                    execution_status="completed",
                ),
            )
        if response.status == ApprovalStatus.CANCELLED:
            reason = response.reason or "Approval request was cancelled"
            return self.event(
                EventType.APPROVAL_CANCELLED,
                {"id": approval_id, "tool_name": tool_name, "reason": reason},
                self.metadata("Approval cancelled").with_terminal_outcome(
                    TERMINAL_OUTCOME_USER_STOPPED,
                    execution_status="cancelled",
                ),
            )
        if response.status == ApprovalStatus.ORPHANED:
            reason = response.reason or "Approval request is orphaned"
            raise _approval_orphaned_tool_error(
                tool_name=tool_name,
                arguments=self.requested_arguments,
                execution_id=self.call_id,
                approval_request_id=approval_id,
                reason=reason,
            )
        if response.status != ApprovalStatus.APPROVED:
            raise ToolExecutionError(
                message=redact_text(f"Approval did not resolve to an executable status for tool '{tool_name}'"),
                tool_name=tool_name,
                inputs=redact_value(self.arguments),
                execution_id=self.call_id,
                is_retryable=False,
                error_type="APPROVAL_INVALID_STATUS",
                details={"approval_request_id": approval_id, "status": response.status.value},
            )
        return None

    def apply_approved_arguments(
        self,
        modified_arguments: dict[str, Any] | None,
        validate_modified_arguments: Callable[[dict[str, Any]], dict[str, Any]] | None,
    ) -> None:
        """Replace ``arguments`` in place with an approver's edits, refusing edits to non-editable evidence."""
        if modified_arguments is None:
            return
        updated_args = dict(modified_arguments)
        if validate_modified_arguments is not None:
            updated_args = validate_modified_arguments(updated_args)
        if (not self.approval_request.arguments_editable or self.server_evidence is not None) and not json_values_equal(
            updated_args, self.requested_arguments
        ):
            raise _approval_tool_error(
                tool_name=self.tool_name,
                arguments=updated_args,
                execution_id=self.call_id,
                message="The approved arguments changed. Request a new preview and approval before retrying.",
                error_type="APPROVAL_ARGUMENTS_CHANGED",
            )
        self.arguments.clear()
        self.arguments.update(updated_args)

    def approved_event(self, response: ApprovalResponse) -> Event:
        return self.event(
            EventType.APPROVAL_APPROVED,
            {
                "id": self.approval_request.id,
                "tool_name": self.tool_name,
                "approver": response.approver,
                "modified_arguments": response.modified_arguments,
            },
            self.metadata("Approval granted"),
        )


async def _open_approval_gate(
    *,
    approval_config: ApprovalConfig,
    context: ExecutionContext,
    tool_id: str,
    tool_name: str,
    arguments: dict[str, Any],
    description: str | None,
    agent_name: str | None,
    interactive: bool,
    unattended: bool,
    display_metadata: dict[str, Any] | None,
    call_id: str | None,
    parent_call_id: str | None,
    root_call_id: str | None,
    approval_server_evidence: dict[str, Any] | None,
    arguments_editable: bool,
) -> _ApprovalGate:
    """Refuse an unreachable approval, then build and register its request before any event is emitted."""
    event_call_id = call_id or context.call_id
    if not unattended and not approval_can_reach_approver(interactive=interactive):
        raise _approval_tool_error(
            tool_name=tool_name,
            arguments=arguments,
            execution_id=event_call_id,
            message=(
                f"'{tool_name}' needs a person to approve it, but this run has no interactive user who can. "
                "Ask the user to make this request from an interactive chat."
            ),
            error_type="APPROVAL_REQUIRES_INTERACTIVE_USER",
        )
    event_parent_call_id = parent_call_id if parent_call_id is not None else context.parent_call_id
    event_root_call_id = root_call_id if root_call_id is not None else context.root_call_id
    mgr = get_approval_manager()
    timeout = approval_config.timeout_seconds
    requested_arguments = dict(arguments)
    server_evidence = _snapshot_approval_server_evidence(
        approval_server_evidence,
        context=context,
        tool_name=tool_name,
        arguments=arguments,
        requested_arguments=requested_arguments,
        event_call_id=event_call_id,
    )
    approval_request = ApprovalRequest(
        tool_id=tool_id,
        tool_name=tool_name,
        arguments=requested_arguments,
        arguments_editable=arguments_editable and server_evidence is None,
        server_evidence=server_evidence,
        description=description,
        conversation_id=context.conversation_id,
        user_id=context.user_id or get_user_id(),
        agent_name=agent_name or get_agent_name(),
        call_id=event_call_id,
        timeout_seconds=timeout,
    )
    durable, approval_request, future = await _register_approval_request(
        approval_request,
        approval_config=approval_config,
        context=context,
        mgr=mgr,
        tool_name=tool_name,
        arguments=arguments,
        requested_arguments=requested_arguments,
        event_call_id=event_call_id,
    )
    if durable is not None:
        timeout = approval_request.timeout_seconds
        server_evidence = approval_request.server_evidence
    return _ApprovalGate(
        mgr=mgr,
        context=context,
        tool_name=tool_name,
        display_metadata=display_metadata,
        call_id=event_call_id,
        parent_call_id=event_parent_call_id,
        root_call_id=event_root_call_id,
        arguments=arguments,
        requested_arguments=requested_arguments,
        approval_request=approval_request,
        durable=durable,
        future=future,
        timeout=timeout,
        server_evidence=server_evidence,
    )


async def handle_executable_approval_workflow(
    *,
    tool_id: str,
    tool_name: str,
    arguments: JsonObject,
    description: str | None,
    approval_config: ApprovalConfig | None,
    context: ExecutionContext,
    agent_name: str | None,
    interactive: bool,
    display_metadata: JsonObject | None = None,
    validate_modified_arguments: Callable[[JsonObject], JsonObject] | None = None,
    on_approved: Callable[[], Awaitable[None]] | None = None,
    call_id: str | None = None,
    parent_call_id: str | None = None,
    root_call_id: str | None = None,
    approval_preview: JsonObject | None = None,
    approval_server_evidence: JsonObject | None = None,
    arguments_editable: bool = True,
    execution_safety: JsonObject | None = None,
    unattended: bool,
) -> AsyncIterator[Event]:
    """Gate an executable boundary with the standard approval events.

    ``interactive`` is the caller's resolved interactivity. An attended run whose approval cannot reach anyone who
    can decide it (see ``approval_can_reach_approver``) fails at once with ``APPROVAL_REQUIRES_INTERACTIVE_USER``
    instead of registering a request nobody will answer.
    ``unattended`` marks an automated (workflow) run: nobody is watching the turn, so the request is the owner's
    pending approval (persisted, with an inbox marker) that the owner answers from their inbox, and an approval with
    no timeout of its own expires after ``UNATTENDED_APPROVAL_TIMEOUT_SECONDS`` instead of waiting forever. Approve
    resumes the run; deny or expiry returns the standard not-executed outcome to the agent.

    ``approval_preview`` is a JSON object the executable derived before the wait (for example the resolved
    recipients of a reply). It reaches the approver as ``content.approval_preview`` on APPROVAL_REQUIRED.

    ``execution_safety`` is the confirmation a write or egress call needs after the conversation read untrusted
    content (``ExecutionSafetyConfirmation.to_dict()``). It reaches the approver as ``content.execution_safety``
    on APPROVAL_REQUIRED so the card can name the operation, its exact targets and where the untrusted content
    came from.

    ``arguments`` is mutated in place when an approver supplies modified
    arguments.

    ``on_approved`` runs after an approving response and before control returns
    to the caller — the last chance to revalidate execution permission that may have
    changed during the approval wait. Raising from it
    aborts dispatch through the standard tool-error path.

    ``approval_config`` must already be policy-resolved by the caller. This helper
    does not re-read ambient ``tool_approval_policies`` ContextVars — those must
    not be consulted across an approval wait after ``tool_runtime_scope`` exits.
    """
    if not (approval_config and approval_config.enabled):
        return
    approval_config = _validated_approval_config(
        approval_config, unattended=unattended, approval_preview=approval_preview
    )
    gate = await _open_approval_gate(
        approval_config=approval_config,
        context=context,
        tool_id=tool_id,
        tool_name=tool_name,
        arguments=arguments,
        description=description,
        agent_name=agent_name,
        interactive=interactive,
        unattended=unattended,
        display_metadata=display_metadata,
        call_id=call_id,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
        approval_server_evidence=approval_server_evidence,
        arguments_editable=arguments_editable,
    )
    durable = gate.durable
    escalation_emitted = False
    escalation_task: asyncio.Task[bool] | None = None
    heartbeat_task: asyncio.Task[None] | None = None
    response_task: asyncio.Task[ApprovalResponse] | None = None
    # The wait starts here, before the approver is even told. Everything until
    # the response resolves is human think-time sitting inside the execution
    # row's ``started_at``.
    approval_requested_at = utc_now_aware()
    try:
        if durable is None or durable.response is None:
            yield gate.required_event(
                tool_id=tool_id, approval_preview=approval_preview, execution_safety=execution_safety
            )
        if durable is not None and durable.response is None:
            raise ApprovalDispatchParked(durable.job_id)
        if approval_config.escalate_on_timeout:
            escalation_task = asyncio.create_task(gate.mgr.wait_for_escalation(gate.approval_request.id, gate.future))
        response_task = asyncio.create_task(_await_approval_response(gate.future, context))
        heartbeat_task = asyncio.create_task(asyncio.sleep(APPROVAL_PENDING_HEARTBEAT_SECONDS))
        wait_tasks: set[asyncio.Task[Any]] = {response_task}
        if escalation_task is not None:
            wait_tasks.add(escalation_task)
        wait_tasks.add(heartbeat_task)

        response: ApprovalResponse
        while True:
            done, _pending = await asyncio.wait(wait_tasks, return_when=asyncio.FIRST_COMPLETED)
            if escalation_task is not None and escalation_task in done:
                wait_tasks.discard(escalation_task)
                if escalation_task.result():
                    escalation_emitted = True
                    yield gate.escalated_event()
                escalation_task = None
            if response_task in done:
                response = response_task.result()
                break
            if heartbeat_task in done:
                wait_tasks.discard(heartbeat_task)
                yield gate.pending_event(escalated=escalation_emitted)
                heartbeat_task = asyncio.create_task(asyncio.sleep(APPROVAL_PENDING_HEARTBEAT_SECONDS))
                wait_tasks.add(heartbeat_task)
    except (OperationCancelled, asyncio.CancelledError, GeneratorExit):
        await gate.cancel()
        raise
    finally:
        await gate.release(escalation_task, heartbeat_task, response_task)

    # The gate is resolved and the work — if any — begins now. Every caller
    # wrote its execution request row before reaching this helper, so the row's
    # ``started_at`` is dispatch time and its ``duration_ms`` would otherwise
    # bill the approver's think-time to the executable.
    await _restamp_execution_start_after_approval(
        context=context,
        call_id=gate.call_id,
        approval_requested_at=approval_requested_at,
    )

    if response.status == ApprovalStatus.TIMEOUT and response.escalated and not escalation_emitted:
        yield gate.escalated_event()
    terminal_event = gate.unapproved_terminal_event(response)
    if terminal_event is not None:
        yield terminal_event
        return

    gate.apply_approved_arguments(response.modified_arguments, validate_modified_arguments)
    if on_approved is not None:
        await on_approved()
    yield gate.approved_event(response)
