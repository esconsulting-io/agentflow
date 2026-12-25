# pyright: reportArgumentType=false
"""Execute tools and sub-agents under a background job lease."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Mapping
import contextlib
from dataclasses import dataclass, field
from datetime import datetime
import json
from time import monotonic
from typing import Any, Literal
import uuid

from pydantic import ValidationError
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from agentflow_core import conversation_part_store
from agentflow_core.agents.delegated_turn_checkpoint_service import prepare_delegated_turn_resume
from agentflow_core.agents.delegation_events import prepare_delegation_event_resume, queue_drained_delegation_wait
from agentflow_core.approval_config import ApprovalConfig
from agentflow_core.artifacts.result_preview import get_full_tool_result
from agentflow_core.batch import internal_wake_jobs
from agentflow_core.batch.async_job_payloads import (
    BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS,
)
from agentflow_core.batch.background_follow_up import (
    build_background_completion_follow_up_payload,
    is_cancelled_background_result,
)
from agentflow_core.batch.background_follow_up_jobs import (
    BackgroundCompletion,
    persist_background_completion_receipt_in_session,
)
from agentflow_core.batch.background_job_steps import (
    _background_display_label,
    _close_runner_quietly,
    _enqueue_unfinished_manager_subtree_stop,
    _log_background_finalize_failure,
)
from agentflow_core.batch.checkpoint_results import _single_result
from agentflow_core.batch.job_cancellation import mark_cancelled
from agentflow_core.batch.job_store import (
    RetryProcessingOutcome,
    defer_processing_job,
    get_status,
    mark_async_job_terminal_in_session,
    mark_completed,
    mark_failed,
    mark_processing,
    retry_processing_job,
    save_results,
)
from agentflow_core.batch.processor import _start_processing_lease_heartbeat
from agentflow_core.batch.subtree_cancellation import schedule_subtree_cancellation
from agentflow_core.cancellation import OperationCancelled, cancelled_outcome, deregister_call
from agentflow_core.catalog.execution_guard import execution_guard, execution_start_guard
from agentflow_core.context.call_registration import register_call
from agentflow_core.context.tool_context import (
    get_user_id,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversation_part_store import ConversationPartStore
from agentflow_core.database.connection import (
    get_database,
)
from agentflow_core.database.conversation_stream_notifications import notify_conversation_stream_changed
from agentflow_core.database.job_control.job_claim import (
    BatchJobClaimLost,
    BatchJobOwnership,
    job_claim_scope,
    lock_processing_claim_in_session,
)
from agentflow_core.database.migration_models import BatchJob
from agentflow_core.database.outbox_contract import HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP
from agentflow_core.exceptions import ToolExecutionError
from agentflow_core.execution.approval_dispatch import ApprovalDispatchParked
from agentflow_core.execution.delegation_events import (
    DelegationParked,
    DelegationResumeUnavailable,
    delegation_resume_scope,
)
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.root_turn_authority import detached_root_turn
from agentflow_core.execution.runtime_context import RuntimeContext
from agentflow_core.execution.sub_agent_model_choice import end_event_run_metadata
from agentflow_core.execution.tool_runtime import ToolRuntimeSnapshot, build_tool_runtime_context
from agentflow_core.execution_contract import (
    TERMINAL_DETAIL_KEYS,
    TERMINAL_OUTCOME_EXECUTION_TIMEOUT,
    TERMINAL_OUTCOME_INCOMPLETE,
    build_execution_part_id,
    execution_status_for_terminal_outcome,
    terminal_outcome_from_metadata,
)
from agentflow_core.job_control.background_result import background_result_extra_metadata, background_result_output_data
from agentflow_core.models.call_overrides import resolve_sub_agent_tool_overrides
from agentflow_core.models.events import (
    USER_INTERACTION_EVENT_TYPES,
    USER_INTERACTION_WAIT_START_EVENTS,
    USER_INTERACTION_WAIT_TERMINAL_EVENTS,
)
from agentflow_core.models.executable import Event, EventType, ExecutionContext, reserve_owned_seq_block
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.llm_stream_diagnostics import summarize_llm_stream_diagnostics
from agentflow_core.outbox_service import enqueue_outbox_in_session, schedule_outbox_apply
from agentflow_core.plugins.knowledge_scope import KnowledgeBaseScopeProjection
from agentflow_core.security.redaction import error_payload_from_exception, redact_text, redact_value
from agentflow_core.stored_tool_results import sub_agent_result_for_parent, tool_result_artifact_ids
from agentflow_core.tool_arguments import (
    parse_tool_input_to_args,
    validate_pydantic_arguments_preserving_explicit_nulls,
)
from agentflow_core.tools.approval_dispatch_waits import approval_policy_for_dispatch, queue_drained_approval_wait
from agentflow_core.tools.executable_approval import (
    approval_terminal_event_from_event,
    handle_executable_approval_workflow,
)
from agentflow_core.utils.datetime_utils import utc_now_aware
from agentflow_core.utils.db_session import write_scope
from agentflow_core.utils.validation import require_trimmed_str

logger = get_logger()
BACKGROUND_JOB_DEFER_SECONDS = 2.0
_APPROVAL_INTERACTION_EVENT_TYPES = frozenset(
    {
        EventType.APPROVAL_REQUIRED,
        EventType.APPROVAL_APPROVED,
        EventType.APPROVAL_DENIED,
        EventType.APPROVAL_TIMEOUT,
        EventType.APPROVAL_CANCELLED,
        EventType.APPROVAL_ESCALATED,
        EventType.APPROVAL_PENDING,
    }
)


async def _persist_background_interaction_event(
    *,
    conversation_id: str,
    root_call_id: str | None,
    job_id: str,
    role: str,
    event: Event,
) -> None:
    if event.type not in USER_INTERACTION_EVENT_TYPES or event.type == EventType.APPROVAL_PENDING:
        return
    interaction_seq = await conversation_part_store.reserve_conversation_part_seq_block(conversation_id, block_size=1)
    await ExecutionService.record_interaction_event(
        conversation_id=conversation_id,
        call_id=event.call_id,
        root_call_id=root_call_id,
        event_type=event.type.value,
        payload=event.interaction_content,
        seq=interaction_seq,
        parent_call_id=event.call_id,
        background=True,
        part_id=f"bg_interaction_{event.call_id}_{interaction_seq}",
        extra_metadata=event.metadata.additional_data if event.metadata is not None else None,
    )
    try:
        await _sync_background_interaction_marker(
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            job_id=job_id,
            role=role,
            event=event,
        )
    except Exception as exc:  # noqa: BLE001 — marker projection is best-effort
        logger.warning(
            f"Failed to sync background {role} interaction marker",
            data={"job_id": job_id, "event_type": event.type.value, "error": str(exc)},
            event="background_job.interaction_marker_sync_failed",
            exc_info=True,
        )


def _background_interaction_marker_id(conversation_id: str, kind: str, request_id: str) -> str:
    key = f"{conversation_id}:{kind}:{request_id}"
    return f"cm_{kind}_{uuid.uuid5(uuid.NAMESPACE_URL, key).hex[:24]}"


def _background_interaction_marker_kind(event_type: EventType) -> str:
    return "needs_approval" if event_type in _APPROVAL_INTERACTION_EVENT_TYPES else "needs_reply"


async def _sync_background_interaction_marker(
    *,
    conversation_id: str,
    root_call_id: str | None,
    job_id: str,
    role: str,
    event: Event,
) -> None:
    """Project background approval/question events into filterable conversation markers."""
    request_id = event.interaction_id

    if event.type in {
        EventType.APPROVAL_REQUIRED,
        EventType.APPROVAL_ESCALATED,
        EventType.APPROVAL_PENDING,
        EventType.QUESTION_REQUIRED,
    }:
        kind = _background_interaction_marker_kind(event.type)
        source_type = "approval_request" if kind == "needs_approval" else "question_request"
        marker_id = _background_interaction_marker_id(conversation_id, kind, request_id)
        marker_value = {
            "request_id": request_id,
            "call_id": event.call_id,
            "parent_call_id": event.parent_call_id,
            "root_call_id": root_call_id or event.root_call_id,
            "background": True,
            "job_id": job_id,
            "role": role,
        }
        if event.type == EventType.APPROVAL_ESCALATED or (
            event.type == EventType.APPROVAL_PENDING and event.interaction_content.get("escalated") is True
        ):
            marker_value["escalated"] = True
        existing = await ConversationService.get_marker(marker_id)
        if existing is None:
            await ConversationService.create_marker(
                conversation_id=conversation_id,
                user_id=get_user_id(),
                kind=kind,
                source_type=source_type,
                source_id=request_id,
                value=marker_value,
                marker_id=marker_id,
            )
        elif not (existing.state == "active" and existing.value == marker_value and existing.resolved_at is None):
            await ConversationService.update_marker(
                marker_id,
                state="active",
                value=marker_value,
            )
        return

    kind = _background_interaction_marker_kind(event.type)
    marker_id = _background_interaction_marker_id(conversation_id, kind, request_id)
    await ConversationService.resolve_marker(marker_id)


async def _consume_background_runner_events(
    *,
    runner: AsyncIterator[Event],
    conversation_id: str | None,
    root_call_id: str | None,
    job_id: str,
    role: str,
    tool_call_id: str,
    interaction_state_changes: asyncio.Queue[tuple[str, bool]] | None = None,
) -> tuple[Any, str, dict[str, Any]]:
    """The call's result and status, and the model data its own END reports for the saved response row."""
    background_result: Any = None
    status = "completed"
    run_metadata: dict[str, Any] = {}
    async for event in runner:
        if interaction_state_changes is not None and event.type in (
            USER_INTERACTION_WAIT_START_EVENTS | USER_INTERACTION_WAIT_TERMINAL_EVENTS
        ):
            interaction_key = event.interaction_id
            interaction_state_changes.put_nowait((interaction_key, event.type in USER_INTERACTION_WAIT_START_EVENTS))
        if conversation_id and event.type in USER_INTERACTION_EVENT_TYPES:
            try:
                if role == "sub-agent" and event.call_id != tool_call_id:
                    await _sync_background_interaction_marker(
                        conversation_id=conversation_id,
                        root_call_id=root_call_id,
                        job_id=job_id,
                        role=role,
                        event=event,
                    )
                else:
                    await _persist_background_interaction_event(
                        conversation_id=conversation_id,
                        root_call_id=root_call_id,
                        job_id=job_id,
                        role=role,
                        event=event,
                    )
            except Exception as exc:  # noqa: BLE001 — interaction projection is best-effort
                logger.error(
                    f"Failed to project background {role} interaction event",
                    data={"job_id": job_id, "event_type": event.type.value, "error": str(exc)},
                    event="background_job.interaction_event_projection_failed",
                    exc_info=True,
                )
        if event.call_id not in {tool_call_id, root_call_id}:
            continue
        terminal_metadata = event.metadata.additional_data if event.metadata else {}
        if (
            event.type == EventType.END
            and status == "failed"
            and terminal_outcome_from_metadata(terminal_metadata)[0] is None
        ):
            continue
        if event.type == EventType.END and event.call_id == tool_call_id and isinstance(event.content, dict):
            run_metadata = end_event_run_metadata(event.content)
        if event.type == EventType.ERROR or (event.type == EventType.END and isinstance(event.content, dict)):
            if event.type == EventType.ERROR:
                background_result = event.content
                diagnostics = summarize_llm_stream_diagnostics(terminal_metadata.get("llm_stream_diagnostics"))
                if diagnostics and isinstance(background_result, dict):
                    background_result = {**background_result, "llm_stream_diagnostics": diagnostics}
            elif isinstance(event.content, dict):  # Always true: an END reaches here only with dict content.
                background_result = get_full_tool_result(event.content.get("result"))
            terminal_outcome, metadata_status = terminal_outcome_from_metadata(terminal_metadata)
            if terminal_outcome is not None:
                if role == "sub-agent":
                    background_result = sub_agent_result_for_parent(background_result)
                background_result = {
                    **(background_result if isinstance(background_result, dict) else {"result": background_result}),
                    "terminal_outcome": terminal_outcome,
                    **{key: terminal_metadata[key] for key in TERMINAL_DETAIL_KEYS if key in terminal_metadata},
                }
            status = metadata_status or (
                "failed"
                if event.type == EventType.ERROR
                or (isinstance(background_result, dict) and background_result.get("success") is False)
                else "completed"
            )
    return background_result, status, run_metadata


def _validate_sub_agent_approval_arguments(
    sub_agent: Any,
    *,
    tool_name: str,
    arguments: dict[str, Any],
) -> dict[str, Any]:
    try:
        return validate_pydantic_arguments_preserving_explicit_nulls(sub_agent.args_schema, arguments)
    except ValidationError as exc:
        raise ToolExecutionError(
            message=redact_text(f"Approved argument changes for sub-agent '{tool_name}' are invalid: {exc}"),
            tool_name=tool_name,
            inputs=redact_value(arguments),
            execution_id=f"approve_{tool_name}",
            is_retryable=False,
            error_type="APPROVAL_ARGUMENT_VALIDATION",
        ) from exc


def _stored_sub_agent_arguments(sub_agent: Any, *, tool_name: str, raw_args: str) -> dict[str, Any]:
    """The arguments a queued sub-agent job was dispatched with, as the sub-agent's tool schema accepts them.

    Retired framework controls (including model and reasoning effort) are omitted from older jobs; the child
    resolves its own model and reasoning. Custom handoff fields with those names remain business input.
    Attempts stored while sub-agents had a ``completion_mode`` control carry that argument too; it is
    left out unless the sub-agent's own input schema declares a field of that name. Arguments an approver edits are
    validated as supplied.
    """
    schema_fields = sub_agent.args_schema.model_fields.keys()
    omitted_field_names = (sub_agent.control_field_names | {"completion_mode"}) - schema_fields
    tool_args = parse_tool_input_to_args(tool_name=tool_name, raw_input=raw_args)
    return {name: value for name, value in tool_args.items() if name not in omitted_field_names}


def _apply_sub_agent_controls(
    *,
    sub_agent: Any,
    tool_args: dict[str, Any],
    runner_kwargs: dict[str, Any],
) -> None:
    """Apply explicit tool-call controls over queued execution options."""

    active_fields = getattr(sub_agent, "control_field_names", frozenset())
    overrides = resolve_sub_agent_tool_overrides(tool_args, active_fields)
    supplied = overrides.supplied_fields
    if "voice" in supplied:
        runner_kwargs["voice"] = overrides.voice
    if "style" in supplied:
        runner_kwargs["style"] = overrides.style
    if "verbosity" in supplied:
        runner_kwargs["verbosity"] = overrides.verbosity


async def _approved_sub_agent_runner(
    *,
    sub_agent: Any,
    approval_config: ApprovalConfig,
    tool_args: dict[str, Any],
    tool_call_id: str,
    tool_name: str,
    conversation_id: str | None,
    message_id: str | None,
    parent_call_id: str,
    root_call_id: str | None,
    cancellation_token: asyncio.Event,
    runner_kwargs: dict[str, Any],
    parent_agent_id: str | None = None,
    expected_relationship_fingerprints: dict[str, str] | None = None,
    unattended: bool,
    continuation_message: str | None = None,
) -> AsyncIterator[Event]:
    tool_args = _validate_sub_agent_approval_arguments(sub_agent, tool_name=tool_name, arguments=tool_args)
    approval_context = ExecutionContext(
        call_id=tool_call_id,
        parent_call_id=parent_call_id,
        root_call_id=root_call_id,
        stream=False,
        verbose=False,
        conversation_id=conversation_id,
        message_id=message_id,
        cancellation_token=cancellation_token,
        user_id=get_user_id(),
    )
    display_metadata = sub_agent.get_display_metadata() if hasattr(sub_agent, "get_display_metadata") else {}
    async for event in handle_executable_approval_workflow(
        tool_id=getattr(sub_agent, "id", tool_name),
        tool_name=tool_name,
        arguments=tool_args,
        description=getattr(sub_agent, "description", None),
        approval_config=approval_config,
        context=approval_context,
        agent_name=None,
        interactive=False,
        display_metadata=display_metadata,
        validate_modified_arguments=lambda updated: _validate_sub_agent_approval_arguments(
            sub_agent,
            tool_name=tool_name,
            arguments=updated,
        ),
        unattended=unattended,
    ):
        yield event
        terminal_event = approval_terminal_event_from_event(
            event,
            call_id=tool_call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            metadata=event.metadata,
        )
        if terminal_event is not None:
            yield terminal_event
            return

    if "blocking" in getattr(sub_agent, "control_field_names", frozenset()):
        tool_args["blocking"] = False
    _apply_sub_agent_controls(
        sub_agent=sub_agent,
        tool_args=tool_args,
        runner_kwargs=runner_kwargs,
    )
    runner_kwargs["model"] = None
    runner_kwargs["reasoning"] = None
    # The request is the replay source for explicit continuations. Save the
    # approved handoff before running so a successor cannot restore rejected input.
    if conversation_id is not None:
        updated = await ConversationPartStore(await get_database()).update_conversation_part(
            build_execution_part_id(conversation_id, tool_call_id), {"input_data": tool_args}
        )
        if updated is None:
            raise RuntimeError(f"Sub-agent execution request {tool_call_id!r} is missing")
    approved_raw_args = json.dumps(tool_args, ensure_ascii=False)
    run_input = approved_raw_args if continuation_message is None else json.dumps({"message": continuation_message})
    child_id = getattr(sub_agent, "_db_agent_id", None) or getattr(sub_agent, "id", None)
    if parent_agent_id is not None and child_id is None:
        raise RuntimeError(f"Sub-agent '{tool_name}' has no resolvable agent id")
    execution_guard_context = (
        execution_start_guard(
            parent_agent_id=parent_agent_id,
            child_agent_ids={str(child_id)},
            expected_relationship_fingerprints=expected_relationship_fingerprints,
        )
        if parent_agent_id is not None and child_id is not None
        else None
    )
    if execution_guard_context is None:
        async for event in sub_agent.execute_as_tool(message=run_input, **runner_kwargs):
            yield event
        return
    async with execution_guard_context:
        async for event in sub_agent.execute_as_tool(message=run_input, **runner_kwargs):
            yield event


async def await_background_runner_result(
    *,
    runner: Any,
    conversation_id: str | None,
    root_call_id: str | None,
    job_id: str,
    role: str,
    tool_call_id: str,
    cancellation_token: asyncio.Event,
    timeout_seconds: float,
) -> tuple[Any, str, dict[str, Any]]:
    interaction_state_changes: asyncio.Queue[tuple[str, bool]] = asyncio.Queue()
    runner_task = asyncio.create_task(
        _consume_background_runner_events(
            runner=runner,
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            job_id=job_id,
            role=role,
            tool_call_id=tool_call_id,
            interaction_state_changes=interaction_state_changes,
        )
    )
    cancel_task = asyncio.create_task(cancellation_token.wait())
    interaction_state_task = asyncio.create_task(interaction_state_changes.get())
    pending_interactions: set[str] = set()
    remaining_timeout = timeout_seconds
    budget_updated_at = monotonic()
    try:
        while not runner_task.done():
            waiting_for_user = bool(pending_interactions)
            done, _pending = await asyncio.wait(
                {runner_task, cancel_task, interaction_state_task},
                timeout=None if waiting_for_user else max(0.0, remaining_timeout),
                return_when=asyncio.FIRST_COMPLETED,
            )
            now = monotonic()
            remaining_timeout = _remaining_execution_timeout(
                remaining_timeout,
                elapsed=now - budget_updated_at,
                waiting_for_user=waiting_for_user,
            )
            budget_updated_at = now

            if runner_task in done:
                break
            if cancel_task in done:
                runner_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await runner_task
                raise OperationCancelled(tool_call_id, cancellation_token=cancellation_token)
            if interaction_state_task in done:
                interaction_key, is_pending = interaction_state_task.result()
                if is_pending:
                    pending_interactions.add(interaction_key)
                else:
                    pending_interactions.discard(interaction_key)
                interaction_state_task = asyncio.create_task(interaction_state_changes.get())
                continue

            runner_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await runner_task
            raise asyncio.TimeoutError
        return await runner_task
    finally:
        cancel_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cancel_task
        interaction_state_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await interaction_state_task
        if not runner_task.done():
            runner_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await runner_task


def _remaining_execution_timeout(
    remaining_timeout: float,
    *,
    elapsed: float,
    waiting_for_user: bool,
) -> float:
    if waiting_for_user:
        return remaining_timeout
    return max(0.0, remaining_timeout - elapsed)


async def _log_terminal_not_applied(job_id: str, *, role: str, tool_call_id: str) -> None:
    current = await get_status(job_id)
    current_status = current.get("status") if current else None
    if current_status == "cancelled":
        logger.info(
            f"Skipping background {role} finalization because job is already cancelled",
            data={"job_id": job_id, "tool_call_id": tool_call_id},
        )
    else:
        logger.warning(
            f"Skipping background {role} finalization because terminal status did not advance",
            data={"job_id": job_id, "tool_call_id": tool_call_id, "current_status": current_status},
            event="background_job.terminal_status_not_advanced",
        )


async def _finalize_unbound_background_job(
    ownership: BatchJobOwnership, *, role: str, terminal_status: str, background_result: Any, tool_call_id: str
) -> None:
    """Mark the terminal status of a background job that belongs to no conversation."""
    job_id = ownership.job_id
    terminal_applied = False
    if terminal_status == "cancelled":
        try:
            terminal_applied = await mark_cancelled(job_id, "Operation cancelled by user request")
        except (ConnectionError, TimeoutError, ValueError, TypeError, RuntimeError) as exc:
            logger.error(
                f"Failed to mark background {role} job cancelled",
                data={"job_id": job_id, "error": str(exc)},
                event="background_job.mark_cancelled_failed",
            )
    elif terminal_status == "completed":
        try:
            terminal_applied = await mark_completed(ownership)
        except (ValueError, TypeError, RuntimeError) as exc:
            logger.error(
                f"Failed to mark background {role} job completed",
                data={"job_id": job_id, "error": str(exc)},
                event="background_job.mark_completed_failed",
            )
    else:
        try:
            terminal_applied = await mark_failed(ownership, str(background_result))
        except (ConnectionError, TimeoutError, ValueError, TypeError, RuntimeError) as exc:
            logger.error(
                f"Failed to mark background {role} job failed",
                data={"job_id": job_id, "error": str(exc)},
                event="background_job.mark_failed_failed",
            )
    if not terminal_applied:
        await _log_terminal_not_applied(job_id, role=role, tool_call_id=tool_call_id)


async def _persist_root_background_completion_receipt(
    session: Any, *, job_id: str, follow_up_payload: dict[str, Any], terminal_status: str
) -> None:
    """Record a root-level background result's input receipt in the terminal transaction."""

    metadata = (await session.execute(select(BatchJob.job_metadata).where(BatchJob.id == job_id))).scalar_one()
    config = metadata["config"]
    if config["parent_call_id"] == config["root_call_id"]:
        # Results and their input receipts become visible together.
        # A parent that reads the result consumes the same input;
        # the delayed delivery job cannot wake it a second time.
        await persist_background_completion_receipt_in_session(
            session,
            completion=BackgroundCompletion.model_validate(follow_up_payload),
            config=config,
            status=terminal_status,
        )


async def finalize_background_job(
    *,
    ownership: BatchJobOwnership,
    tool_call_id: str,
    tool_name: str,
    conversation_id: str | None,
    role: str,
    success: bool,
    producer_outcome: Literal["completed", "failed"] | None,
    background_result: Any,
    run_metadata: Mapping[str, Any],
    terminal_status: str | None = None,
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None,
) -> None:
    """Persist a background call's terminal state; ``run_metadata`` is the model data its own END reported."""
    job_id = ownership.job_id
    output_data = background_result_output_data(background_result)
    terminal_status = terminal_status or (
        "cancelled" if is_cancelled_background_result(background_result) else ("completed" if success else "failed")
    )
    is_cancelled = terminal_status == "cancelled"
    terminal_error = None if terminal_status != "failed" else str(background_result)

    if not conversation_id:
        await _finalize_unbound_background_job(
            ownership,
            role=role,
            terminal_status=terminal_status,
            background_result=background_result,
            tool_call_id=tool_call_id,
        )
        return

    request_part_id = build_execution_part_id(conversation_id, tool_call_id)
    try:
        db = await get_database()
    except (ConnectionError, TimeoutError, ValueError, TypeError, RuntimeError, SQLAlchemyError) as exc:
        _log_background_finalize_failure(
            role=role, job_id=job_id, conversation_id=conversation_id, tool_call_id=tool_call_id, exc=exc
        )
        return
    display_label = await _background_display_label(
        db, request_part_id, role=role, job_id=job_id, tool_call_id=tool_call_id
    )

    follow_up_payload = None
    if not is_cancelled:
        follow_up_payload = build_background_completion_follow_up_payload(
            job_id=job_id,
            conversation_id=conversation_id,
            role=role,
            tool_name=tool_name,
            tool_call_id=tool_call_id,
            success=success,
            result=background_result,
            trigger_display=f"{display_label or f'Background {role}'} {terminal_status}",
            knowledge_base_scope=knowledge_base_scope,
        )

    terminal_applied = False
    outbox_id: str | None = None
    subtree_stop: tuple[str, dict[str, Any], str, str] | None = None
    try:
        # Boundary: owns its transaction; the follow-up outbox apply and stream notices run after it commits.
        async with write_scope(db, None) as session:
            await lock_processing_claim_in_session(session, ownership)
            completed_part = await ExecutionService.complete_execution_part(
                part_id=request_part_id,
                output_data=output_data,
                error_info=output_data if terminal_status == "failed" else None,
                status=terminal_status,
                extra_metadata={**(background_result_extra_metadata(background_result) or {}), **run_metadata} or None,
                session=session,
            )
            if completed_part is None:
                raise ValueError(f"Background {role} execution part not found: {tool_call_id}")
            if follow_up_payload is not None:
                outbox_id = await enqueue_outbox_in_session(
                    session,
                    HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP,
                    follow_up_payload,
                )
            terminal_applied = await mark_async_job_terminal_in_session(
                session,
                ownership=ownership,
                status=terminal_status,
                producer_outcome=producer_outcome,
                error=terminal_error,
            )
            if not terminal_applied:
                raise BatchJobClaimLost("Background producer lost its claim before terminal commit")
            if follow_up_payload is not None:
                await _persist_root_background_completion_receipt(
                    session, job_id=job_id, follow_up_payload=follow_up_payload, terminal_status=terminal_status
                )
            if role == "sub-agent" and terminal_status in {"failed", "cancelled"}:
                subtree_stop = await _enqueue_unfinished_manager_subtree_stop(
                    session,
                    job_id=job_id,
                    conversation_id=conversation_id,
                    tool_call_id=tool_call_id,
                    is_cancelled=is_cancelled,
                )
    except (ConnectionError, TimeoutError, ValueError, TypeError, RuntimeError, SQLAlchemyError) as exc:
        _log_background_finalize_failure(
            role=role, job_id=job_id, conversation_id=conversation_id, tool_call_id=tool_call_id, exc=exc
        )
        return

    if not terminal_applied:
        await _log_terminal_not_applied(job_id, role=role, tool_call_id=tool_call_id)
        return

    try:
        await notify_conversation_stream_changed(conversation_id)
    except (ConnectionError, TimeoutError, ValueError, TypeError, RuntimeError) as exc:
        logger.warning(
            f"Failed to notify conversation stream after background {role} completion",
            data={"job_id": job_id, "conversation_id": conversation_id, "error": str(exc)},
            event="background_job.stream_notify_failed",
        )

    if subtree_stop is not None:
        subtree_job_id, subtree_payload, tenant_id, user_id = subtree_stop
        schedule_subtree_cancellation(subtree_job_id, subtree_payload, tenant_id=tenant_id, user_id=user_id)

    if outbox_id is not None and follow_up_payload is not None:
        try:
            schedule_outbox_apply(outbox_id, HANDLER_TRIGGER_BACKGROUND_FOLLOW_UP, follow_up_payload)
        except (ValueError, TypeError, RuntimeError) as exc:
            logger.warning(
                f"Failed to schedule background {role} follow-up outbox apply",
                data={"job_id": job_id, "conversation_id": conversation_id, "error": str(exc)},
                event="background_job.follow_up_schedule_failed",
            )


@dataclass
class _ProducerOutcome:
    """What a background producer run left for its finalization."""

    background_result: Any = None
    run_metadata: dict[str, Any] = field(default_factory=dict)
    success: bool = False
    background_terminal_status: str | None = None
    scheduler_cancelled: bool = False
    delegation_parked: bool = False
    approval_parked: bool = False
    delegation_resume_unavailable: bool = False
    normal_producer_phase: bool = True
    claim_lost: bool = False
    result_records: list[dict[str, Any]] | None = None


async def _run_background_producer(
    outcome: _ProducerOutcome,
    *,
    ownership: BatchJobOwnership,
    runner: Any,
    role: str,
    job_id: str,
    tool_call_id: str,
    tool_name: str,
    conversation_id: str | None,
    root_call_id: str | None,
    cancellation_token: asyncio.Event,
    timeout_seconds: float,
) -> None:
    """Run the producer, recording its result or park/cancel/timeout state on ``outcome``."""
    try:
        resume_state = None
        if ownership.has_native_event_wait:
            resume_state = await prepare_delegation_event_resume(ownership)
        elif role == "sub-agent" and ownership.operation == "sub_agent_async" and ownership.generation > 1:
            resume_state = await prepare_delegated_turn_resume(ownership)
        async with asyncio.timeout(timeout_seconds) if ownership.has_native_event_wait else contextlib.nullcontext():
            with delegation_resume_scope(resume_state):
                (
                    outcome.background_result,
                    background_status,
                    outcome.run_metadata,
                ) = await await_background_runner_result(
                    runner=runner,
                    conversation_id=conversation_id,
                    root_call_id=root_call_id,
                    job_id=job_id,
                    role=role,
                    tool_call_id=tool_call_id,
                    cancellation_token=cancellation_token,
                    timeout_seconds=timeout_seconds,
                )
        outcome.normal_producer_phase = background_status != "cancelled" and not (
            isinstance(outcome.background_result, dict)
            and outcome.background_result.get("terminal_outcome") == TERMINAL_OUTCOME_INCOMPLETE
        )
        if role == "sub-agent":
            outcome.background_result = sub_agent_result_for_parent(outcome.background_result)
        tool_result_artifact_ids(outcome.background_result)
        outcome.success = background_status == "completed"
        outcome.background_terminal_status = background_status
        result_status = "cancelled" if background_status == "cancelled" else None
        if background_status == "failed":
            logger.error(
                f"Background {role} job failed via event stream",
                data={
                    "job_id": job_id,
                    "tool_call_id": tool_call_id,
                    "tool_name": tool_name,
                    "error_message": outcome.background_result.get("error_message")
                    if isinstance(outcome.background_result, dict)
                    else str(outcome.background_result),
                    "error_type": outcome.background_result.get("error_type")
                    if isinstance(outcome.background_result, dict)
                    else None,
                },
                event="background_job.failed",
            )
        outcome.result_records = _single_result(outcome.success, outcome.background_result, status=result_status)
    except ApprovalDispatchParked as exc:
        if exc.job_id != job_id:
            raise ValueError("Approval park does not match the processing job") from exc
        outcome.scheduler_cancelled = True
        outcome.approval_parked = True
    except DelegationParked as exc:
        if exc.task_id != job_id:
            raise ValueError("Native delegation park does not match the processing job") from exc
        outcome.scheduler_cancelled = True
        outcome.delegation_parked = True
    except DelegationResumeUnavailable as exc:
        if exc.task_id != job_id or not ownership.has_native_event_wait:
            raise ValueError("Native authorization deferral does not match the processing job") from exc
        outcome.scheduler_cancelled = True
        outcome.delegation_resume_unavailable = True
    except OperationCancelled as exc:
        outcome.normal_producer_phase = False
        outcome.background_terminal_status = execution_status_for_terminal_outcome(exc.terminal_outcome)
        outcome.background_result = {
            "cancelled": outcome.background_terminal_status == "cancelled",
            "status": outcome.background_terminal_status,
            "terminal_outcome": exc.terminal_outcome,
        }
        try:
            await save_results(
                ownership,
                _single_result(
                    False,
                    outcome.background_result,
                    status="cancelled" if outcome.background_result["cancelled"] else None,
                ),
            )
        except (ConnectionError, TimeoutError, ValueError) as e:
            logger.warning(
                f"Failed to save cancellation result for {role} job {job_id}: {type(e).__name__}",
                event="background_job.cancellation_result_save_failed",
            )
    except asyncio.TimeoutError:
        outcome.background_terminal_status = "failed"
        outcome.background_result = {
            "error_message": f"Background {role} job timed out after {int(timeout_seconds)} seconds",
            "error_type": "TIMEOUT",
            "timeout_seconds": timeout_seconds,
            "terminal_outcome": TERMINAL_OUTCOME_EXECUTION_TIMEOUT,
        }
        try:
            await save_results(ownership, _single_result(False, outcome.background_result))
        except (ValueError, TypeError, RuntimeError) as e:
            logger.warning(
                f"Failed to save timeout result for {role} job {job_id}: {type(e).__name__}",
                event="background_job.timeout_result_save_failed",
            )
    except asyncio.CancelledError:
        outcome.scheduler_cancelled = True
        logger.warning(
            f"Background {role} job cancelled externally (CancelledError)",
            data={"job_id": job_id, "tool_call_id": tool_call_id, "tool_name": tool_name},
            event="background_job.cancelled_externally",
        )
        raise
    except BatchJobClaimLost:
        outcome.scheduler_cancelled = True
        outcome.claim_lost = True
        return
    except Exception as exc:  # noqa: BLE001 - actual producer/result-shaping boundary, not persistence
        logger.warning("Background batch producer failed", event="batch.producer_failed", exc_info=True)
        outcome.background_terminal_status = "failed"
        outcome.background_result = error_payload_from_exception(exc)
        if isinstance(exc, ToolExecutionError):
            outcome.background_result["error_type"] = redact_text(exc.error_type)
        outcome.result_records = _single_result(False, outcome.background_result)
        outcome.result_records[0]["error"] = outcome.background_result["error_message"]


async def _settle_background_producer(
    outcome: _ProducerOutcome,
    *,
    ownership: BatchJobOwnership,
    tool_call_id: str,
    tool_name: str,
    conversation_id: str | None,
    role: str,
    knowledge_base_scope: KnowledgeBaseScopeProjection | None,
) -> None:
    """Finalize a producer run, or hand a parked or deferred one back to its wait or retry queue."""
    if not outcome.scheduler_cancelled:
        await finalize_background_job(
            ownership=ownership,
            tool_call_id=tool_call_id,
            tool_name=tool_name,
            conversation_id=conversation_id,
            role=role,
            success=outcome.success,
            producer_outcome=(
                outcome.background_terminal_status
                if outcome.normal_producer_phase and outcome.background_terminal_status in {"completed", "failed"}
                else None
            ),
            background_result=outcome.background_result,
            run_metadata=outcome.run_metadata,
            terminal_status=outcome.background_terminal_status,
            knowledge_base_scope=knowledge_base_scope,
        )

    elif outcome.approval_parked:
        await queue_drained_approval_wait(ownership)
    elif outcome.delegation_parked:
        await queue_drained_delegation_wait(ownership)
    elif outcome.delegation_resume_unavailable:
        retry = await retry_processing_job(
            ownership,
            "Native runtime scope authority is temporarily unavailable",
            max_attempts=internal_wake_jobs.INTERNAL_WAKE_JOB_MAX_ATTEMPTS,
            retry_backoff_seconds=internal_wake_jobs.INTERNAL_WAKE_RETRY_BACKOFF_SECONDS,
            normal_producer_outcome="deferred",
        )
        if retry is RetryProcessingOutcome.EXHAUSTED:
            failure = {
                "error_type": "NATIVE_SCOPE_UNAVAILABLE",
                "error_message": "Native runtime scope authorization exhausted its retry budget",
            }
            await save_results(ownership, _single_result(False, failure))
            await finalize_background_job(
                ownership=ownership,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                conversation_id=conversation_id,
                role=role,
                success=False,
                producer_outcome="failed",
                background_result=failure,
                run_metadata={},
                terminal_status="failed",
                knowledge_base_scope=knowledge_base_scope,
            )


async def _execute_background_job(
    *,
    job_id: str,
    runner: Any,
    role: str,
    tool_call_id: str,
    tool_name: str,
    conversation_id: str | None,
    root_call_id: str | None,
    cancellation_token: asyncio.Event,
    timeout_seconds: float,
    knowledge_base_scope: KnowledgeBaseScopeProjection | None = None,
) -> None:
    """Shared lifecycle for background tool and sub-agent jobs.

    Handles: mark_processing, run → await result, save_results,
    error/cancel/timeout handling, finalize_background_job, deregister_call.
    """
    outcome = _ProducerOutcome()
    heartbeat_stop = asyncio.Event()
    heartbeat_task: asyncio.Task[None] | None = None
    try:
        ownership = await mark_processing(job_id)
    except (ValueError, TypeError, RuntimeError):
        logger.warning(
            f"mark_processing raised for {role} job {job_id}; cleaning up",
            exc_info=True,
            event="background_job.mark_processing_failed",
        )
        await _close_runner_quietly(runner)
        await deregister_call(job_id)
        raise
    if ownership is None:
        await _close_runner_quietly(runner)
        await deregister_call(job_id)
        logger.info(
            f"Skipping background {role} job because job is not queued",
            data={"job_id": job_id, "tool_call_id": tool_call_id},
        )
        return
    with detached_root_turn(), job_claim_scope(ownership):
        if cancellation_token.is_set() and cancelled_outcome(cancellation_token) == TERMINAL_OUTCOME_INCOMPLETE:
            # Fail-closed registration: run only once remote Stop can observe this job.
            await _close_runner_quietly(runner)
            try:
                await defer_processing_job(
                    ownership, "Cancellation registration unavailable", delay_seconds=BACKGROUND_JOB_DEFER_SECONDS
                )
            finally:
                await deregister_call(job_id)
            return
        try:
            # The job has just been claimed and nothing runs between here and the
            # runner, so this is when the work begins. The request row's
            # ``started_at`` is still queue-entry time from dispatch; leaving it
            # there makes ``duration_ms`` the queue wait plus the work.
            if conversation_id:
                await ExecutionService.begin_queued_execution_part(
                    build_execution_part_id(conversation_id, tool_call_id), started_at=utc_now_aware()
                )
        except (ValueError, TypeError, RuntimeError) as e:
            logger.warning(
                f"Failed to mark {role} job as running (tool_call_id={tool_call_id}): {type(e).__name__}",
                event="background_job.mark_running_failed",
            )
        heartbeat_task = _start_processing_lease_heartbeat(ownership=ownership, role=role, stop_event=heartbeat_stop)
        try:
            await _run_background_producer(
                outcome,
                ownership=ownership,
                runner=runner,
                role=role,
                job_id=job_id,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                conversation_id=conversation_id,
                root_call_id=root_call_id,
                cancellation_token=cancellation_token,
                timeout_seconds=timeout_seconds,
            )
            if outcome.claim_lost:
                return
            if outcome.result_records is not None:
                await save_results(ownership, outcome.result_records)
        except BatchJobClaimLost:
            outcome.scheduler_cancelled = True
            return
        except BaseException:
            # A result-store failure must not finalize an unsaved in-memory
            # result. The existing stale-claim owner retains recovery authority.
            outcome.scheduler_cancelled = True
            raise
        finally:
            try:
                if hasattr(runner, "aclose"):
                    await runner.aclose()
            finally:
                heartbeat_stop.set()
                if heartbeat_task is not None:
                    with contextlib.suppress(asyncio.CancelledError):
                        await heartbeat_task
                await deregister_call(job_id)
            await _settle_background_producer(
                outcome,
                ownership=ownership,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                conversation_id=conversation_id,
                role=role,
                knowledge_base_scope=knowledge_base_scope,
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
    depth: int,
    selected_tools: list[str] | None = None,
    initial_seq: int | None = None,
    seq_block_end: int | None = None,
    temperature: float | None = None,
    max_tokens: int | None = None,
    top_p: float | None = None,
    frequency_penalty: float | None = None,
    presence_penalty: float | None = None,
    include_reasoning: bool | None = None,
    show_reasoning: bool | None = None,
    voice: str | None = None,
    style: str | None = None,
    verbosity: str | None = None,
    skip_initial_pending_injection_check: bool = False,
    continuation_message: str | None = None,
    user_turn_started_at: datetime | None = None,
    persist_trace_phases: bool = False,
    request_context: RuntimeContext | None = None,
    approval_config: ApprovalConfig | None = None,
    approval_wait_id: str | None = None,
    timeout_seconds: float = BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS,
    parent_agent_id: str | None = None,
    expected_relationship_fingerprints: dict[str, str] | None = None,
) -> None:
    """Execute a queued background sub-agent job and persist terminal state.

    Serialized model and reasoning overrides from older jobs are retired: the child resolves its own settings.
    """
    cancellation_token = await register_call(job_id, require_distributed=True)
    try:
        if type(persist_trace_phases) is not bool:
            raise ValueError("persist_trace_phases must be a boolean")
        runner_kwargs = {
            "call_id": tool_call_id,
            "parent_call_id": parent_call_id,
            "root_call_id": root_call_id,
            "stream": False,
            "verbose": False,
            "conversation_id": conversation_id,
            "message_id": message_id,
            "conversation_history": scoped_history,
            "depth": depth,
            "selected_tools": selected_tools,
            "initial_seq": initial_seq,
            "seq_block_end": seq_block_end,
            "model": None,
            "temperature": temperature,
            "max_tokens": max_tokens,
            "top_p": top_p,
            "frequency_penalty": frequency_penalty,
            "presence_penalty": presence_penalty,
            "reasoning": None,
            "include_reasoning": include_reasoning,
            "show_reasoning": show_reasoning,
            "voice": voice,
            "style": style,
            "verbosity": verbosity,
            "skip_initial_pending_injection_check": skip_initial_pending_injection_check,
            "user_turn_started_at": user_turn_started_at,
            "persist_trace_phases": persist_trace_phases,
            "request_context": request_context,
            "cancellation_token": cancellation_token,
        }
        if "blocking" in getattr(sub_agent, "control_field_names", frozenset()):
            runner_kwargs["blocking"] = False
        tool_args = _stored_sub_agent_arguments(sub_agent, tool_name=tool_name, raw_args=raw_args)
        if continuation_message is not None:
            require_trimmed_str(continuation_message, "continuation_message")
        run_input = (
            json.dumps(tool_args, ensure_ascii=False)
            if continuation_message is None
            else json.dumps({"message": continuation_message}, ensure_ascii=False)
        )
        _apply_sub_agent_controls(sub_agent=sub_agent, tool_args=tool_args, runner_kwargs=runner_kwargs)
        if approval_wait_id is not None:
            approval_config = await approval_policy_for_dispatch(job_id, approval_wait_id, tool_call_id)
        if approval_config and approval_config.enabled:
            runner = _approved_sub_agent_runner(
                sub_agent=sub_agent,
                approval_config=approval_config,
                tool_args=tool_args,
                tool_call_id=tool_call_id,
                tool_name=tool_name,
                conversation_id=conversation_id,
                message_id=message_id,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                cancellation_token=cancellation_token,
                runner_kwargs=runner_kwargs,
                parent_agent_id=parent_agent_id,
                expected_relationship_fingerprints=expected_relationship_fingerprints,
                unattended=request_context is not None and request_context.automated,
                continuation_message=continuation_message,
            )
        else:
            runner = sub_agent.execute_as_tool(
                message=run_input,
                **runner_kwargs,
            )
            if parent_agent_id is not None:
                child_id = getattr(sub_agent, "_db_agent_id", None) or getattr(sub_agent, "id", None)
                if child_id is None:
                    raise RuntimeError(f"Sub-agent '{tool_name}' has no resolvable agent id")
                unguarded_runner = runner

                async def _guarded_runner() -> AsyncIterator[Event]:
                    async with execution_start_guard(
                        parent_agent_id=parent_agent_id,
                        child_agent_ids={str(child_id)},
                        expected_relationship_fingerprints=expected_relationship_fingerprints,
                    ):
                        async for event in unguarded_runner:
                            yield event

                runner = _guarded_runner()
    except Exception:
        await deregister_call(job_id)
        raise
    execution_kwargs: dict[str, Any] = {}
    if request_context is not None and request_context.knowledge_base_scope is not None:
        execution_kwargs["knowledge_base_scope"] = request_context.knowledge_base_scope
    await _execute_background_job(
        job_id=job_id,
        runner=runner,
        role="sub-agent",
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        conversation_id=conversation_id,
        root_call_id=root_call_id,
        cancellation_token=cancellation_token,
        timeout_seconds=timeout_seconds,
        **execution_kwargs,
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
    runtime_snapshot: ToolRuntimeSnapshot,
    approval_config_override: Any = None,
    has_approval_config_override: bool = False,
    locked_arguments: Mapping[str, Any] | None = None,
    filled_arguments: Mapping[str, Any] | None = None,
    persist_trace_phases: bool = False,
    timeout_seconds: float = BACKGROUND_ASYNC_JOB_TIMEOUT_SECONDS,
    tool_assignment_agent_id: str | None = None,
    executing_agent_id: str | None = None,
    expected_tool_fingerprints: dict[str, str] | None = None,
) -> None:
    """Execute a queued background tool job and persist terminal state."""
    cancellation_token = await register_call(job_id, require_distributed=True)
    try:
        if type(persist_trace_phases) is not bool:
            raise ValueError("persist_trace_phases must be a boolean")
        run_kwargs: dict[str, Any] = {
            "input": raw_args,
            "call_id": tool_call_id,
            "parent_call_id": parent_call_id,
            "root_call_id": root_call_id,
            "stream": False,
            "verbose": False,
            "conversation_id": conversation_id,
            "message_id": message_id,
            "runtime": build_tool_runtime_context(
                call_id=tool_call_id,
                parent_call_id=parent_call_id,
                root_call_id=root_call_id,
                conversation_id=conversation_id,
                message_id=message_id,
                agent_id=executing_agent_id if executing_agent_id is not None else tool_assignment_agent_id,
                cancellation_token=cancellation_token,
                request_context=runtime_snapshot.to_request_context(),
            ),
            "cancellation_token": cancellation_token,
            "persist_trace_phases": persist_trace_phases,
        }
        if conversation_id and persist_trace_phases:
            # The tool's context persists its trace phases with its own seqs,
            # so it writes from a block it owns, never from 0.
            run_kwargs["initial_seq"], run_kwargs["seq_block_end"] = await reserve_owned_seq_block(conversation_id)
        if has_approval_config_override:
            run_kwargs["approval_config_override"] = approval_config_override
        if locked_arguments:
            run_kwargs["locked_arguments"] = locked_arguments
        if filled_arguments is not None:
            # The values the dispatching turn recorded for this call; a job queued without them resolves its own.
            run_kwargs["filled_arguments"] = filled_arguments
        if tool_assignment_agent_id is not None:
            run_kwargs["execution_guard"] = execution_guard(
                agent_id=tool_assignment_agent_id,
                tool_names={tool_name},
                expected_tool_fingerprints=expected_tool_fingerprints,
            )
        runner = tool_obj.run(**run_kwargs)
    except Exception:
        await deregister_call(job_id)
        raise
    execution_kwargs: dict[str, Any] = {}
    if runtime_snapshot.resources.knowledge_base_scope is not None:
        execution_kwargs["knowledge_base_scope"] = runtime_snapshot.resources.knowledge_base_scope
    await _execute_background_job(
        job_id=job_id,
        runner=runner,
        role="tool",
        tool_call_id=tool_call_id,
        tool_name=tool_name,
        conversation_id=conversation_id,
        root_call_id=root_call_id,
        cancellation_token=cancellation_token,
        timeout_seconds=timeout_seconds,
        **execution_kwargs,
    )


__all__ = [
    "process_sub_agent_job",
    "process_tool_job",
]
