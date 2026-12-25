"""Run model and tool turns, including retries, continuations and the final turn."""

import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable
import contextlib
import dataclasses
import random
import time
from typing import TYPE_CHECKING, Any

from agentflow_core.agents import foreground_continuations as continuations
from agentflow_core.agents._models import (
    ChatTurnResult,
    TurnOutcome,
    _RunState,
)
from agentflow_core.agents._turn_budget_note import append_turn_budget_note, remove_turn_budget_note
from agentflow_core.agents.delegated_turn_checkpoint_service import save_delegated_turn_checkpoint
from agentflow_core.agents.delegation_events import save_delegation_turn_budget_checkpoint
from agentflow_core.agents.foreground_catalog import foreground_catalog_is_resumable
from agentflow_core.agents.nonblocking_questions import mark_nonblocking_question_answers_delivered
from agentflow_core.agents.tool_dispatch import _record_context_error
from agentflow_core.agents.turn_diagnostics import (
    _complete_trace_phase,
    _dispatch_trace_phase_completion,
    _stream_diagnostics_metadata,
)
from agentflow_core.agents.turn_response import (
    _await_required_transcript_writes,
    _build_final_response_delta,
    _generated_content_validation_error_event,
    _is_client_visible_content_delta,
    _public_turn_content,
    _response_guardrail_evaluation_error_event,
    _segment_part_id,
)
from agentflow_core.agents.turn_steps import (
    ModelTurnRequest,
    ToolCallsRequest,
)
from agentflow_core.artifacts.writer import ArtifactPresentationContractError
from agentflow_core.batch.child_notice_receipts import record_input_receipts
from agentflow_core.cancellation import OperationCancelled, await_with_cancellation
from agentflow_core.citations.keys import CITATION_AUTHORITY_METADATA_KEY
from agentflow_core.config.settings import LLM_STREAM_RETRY_MAX_TOTAL
from agentflow_core.context.message_roles import (
    ACTIVE_TURN_RUNTIME_CONTEXT_KEY,
    INJECTED_CONTINUATION_KEY,
    MessageRole,
    active_turn_system_message,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.history_reads import attach_child_notice_result
from agentflow_core.conversations.history_rebuilder import stamp_user_message
from agentflow_core.conversations.system_events import persist_built_system_event
from agentflow_core.database.base import SYSTEM_EVENT_PART_TYPES, ConversationPartData
from agentflow_core.database.job_control.job_claim import current_job_claim
from agentflow_core.database.job_control.job_identity import sub_agent_async_job_id
from agentflow_core.database.job_control.root_turn_authority import (
    RootTurnAuthorityUnavailable,
    check_current_root_turn,
)
from agentflow_core.execution.approval_dispatch import ApprovalDispatchParked
from agentflow_core.execution.background_turn_priority import yield_to_foreground
from agentflow_core.execution.delegation_events import DelegationResumeState, resumed_delegation
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.execution.response_policy import prepare_reply
from agentflow_core.execution.runtime_context import AgentInvocationMode
from agentflow_core.execution.trace_phases import (
    TracePhase,
    queue_trace_phase_persistence,
)
from agentflow_core.execution_contract import (
    HANDLER_RECORD_AGENT_REASONING_SEGMENT,
    RootTurnAuthorityLost,
    is_execution_request_part_type,
)
from agentflow_core.live_content import STRUCTURED_PREVIEW_CONTENT_TYPE
from agentflow_core.llm.litellm_service import (
    ResponsesPreOutputEOFError,
    StreamIdleTimeout,
)
from agentflow_core.llm.model_registry import temperature_range_error
from agentflow_core.llm.providers.errors import interactive_retryable_errors, sdk_refuses_retry
from agentflow_core.llm.retry_manager import log_provider_retry_exhausted, provider_retry_after_seconds
from agentflow_core.model_requests.message_seq import SEQ_KEY
from agentflow_core.models.call_overrides import LLM_CALL_OVERRIDES_ADAPTER
from agentflow_core.models.executable import (
    RESULT_SEGMENT_DISCARD_KEY,
    Event,
    EventMetadata,
    EventType,
    ExecutionContext,
    adopt_owned_seq_block,
    ensure_owned_seq_capacity,
)
from agentflow_core.models.system_events import (
    ROOT_MID_TURN_DELIVERY_TRIGGER_TYPES,
    SystemEventKind,
    SystemEventTriggerType,
    build_system_event,
    project_system_event_timeline_metadata,
)
from agentflow_core.observability import runtime_events
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.tracing import start_span as _agent_start_span
from agentflow_core.observability.usage_context import get_agent_id
from agentflow_core.outbox.outbox_latency import record_outbox_enqueue_duration_metric
from agentflow_core.outbox_service import enqueue_outbox
from agentflow_core.security.redaction import redact_text
from agentflow_core.tools.foreground_approvals import (
    AgentApprovalContinuation,
    AgentApprovalInvocation,
    capture_agent_approval_events,
    captured_agent_approval_continuation,
    foreground_approval_context_is_eligible,
    resumed_foreground_agent_continuation,
)
from agentflow_core.utils.datetime_utils import iso_or_none

if TYPE_CHECKING:
    from agentflow_core.agents.agent import Agent

logger = get_logger()


_EMPTY_RESPONSE_MAX_RETRIES = 1
_TURN_STREAM_MAX_RETRIES = 2


def _forced_final_wrap_up_directive(
    response_format: dict[str, Any] | None,
    invocation_mode: AgentInvocationMode | None,
) -> str:
    if response_format is not None:
        return (
            "Return only one JSON object that satisfies the requested response_format, using the work completed so far."
        )
    if invocation_mode is AgentInvocationMode.DELEGATED:
        return (
            "Deliver your reply to the parent agent now, in plain prose, from the work completed so far: "
            "state what was completed, what was not, any side effects already performed, and the exact next step."
        )
    return (
        "Deliver your answer to the user now, in plain prose, from the work completed "
        "so far. Be explicit about completeness: state what was finished and verified, "
        "and if any part of the request was not completed, say so plainly and name the "
        "concrete next step — do not present partial results as a complete answer."
    )


def _empty_response_retry_backoff(attempt: int) -> float:
    return 0.25 * attempt


def _empty_response_retry_status_content(attempt: int) -> dict[str, Any]:
    return {
        "status": "retrying_empty_response",
        "empty_response_attempt": attempt,
    }


class TurnLoopMixin:
    """Decide whether to continue, retry or finish after each model step."""

    async def _run_turn_loop(
        self,
        *,
        context: ExecutionContext,
        run_state: _RunState,
    ) -> AsyncGenerator[Event, None]:
        """Drive the turn loop: per-turn dispatch + forced final turn when max_turns hit."""
        if TYPE_CHECKING:
            assert isinstance(self, Agent)

        async for event in self._initial_turn_notices(run_state, context):
            yield event
        ts = run_state.turn_state
        conversation_part_ids_appended_as_continuations: set[str] = set(run_state.initial_input_part_ids)
        if run_state.resumed_final_answer is not None:
            pending, pending_error = await self._has_pending_continuation_parts(
                context=context,
                run_state=run_state,
                conversation_part_ids_appended_as_continuations=conversation_part_ids_appended_as_continuations,
            )
            if pending_error is not None:
                raise pending_error
            if not pending:
                # Nothing new reached this invocation: its persisted answer is the result. Another model call
                # would send a history that ends with an assistant message.
                context.final_result_override = run_state.resumed_final_answer
                ts.completed = True

        while not ts.completed and run_state.turn_budget.has_turn_available(ts.turn):
            # A turn that lost its root-turn authority must not start another model call.
            check_current_root_turn()
            if continuations.foreground_join_is_eligible(context, run_state.request_context):
                await continuations.begin_foreground_model_dispatch(context)
            await yield_to_foreground(call_id=context.call_id)
            outcome = TurnOutcome.CONTINUE
            async with contextlib.aclosing(
                self._run_turn(
                    context=context,
                    run_state=run_state,
                    conversation_part_ids_appended_as_continuations=conversation_part_ids_appended_as_continuations,
                )
            ) as owned_stream:
                async for event, turn_outcome in owned_stream:
                    if event is not None:
                        yield event
                    if turn_outcome is not None:
                        outcome = turn_outcome

            await self._checkpoint_delegated_turn_budget(context, run_state)

            if outcome == TurnOutcome.COMPLETED:
                # External input can land during the just-finished turn — after
                # its top-of-turn input check but while the run is still
                # processing — so it would otherwise be stranded. Re-check once
                # before exiting and take one more turn to append it. Bounded so
                # repeated external input cannot uncap the run.
                can_recheck_completion = run_state.turn_budget.can_recheck_completion_continuation()
                completion_check_possible = context.conversation_id is not None and (
                    (context.parent_call_id is None and run_state.root_user_message_seq is not None)
                    or (context.parent_call_id is not None and not run_state.is_blocking_sub_agent)
                )
                pending_completion_continuation = False
                completion_check_phase = None
                if completion_check_possible:
                    completion_check_phase = TracePhase.start(
                        context,
                        "check_completion_continuations",
                        "Check completion continuations",
                        input_data={"turn": ts.turn},
                    )
                    yield completion_check_phase.start_event()
                    completion_check_error: BaseException | None = None
                    try:
                        (
                            pending_completion_continuation,
                            completion_check_error,
                        ) = await self._has_pending_continuation_parts(
                            context=context,
                            run_state=run_state,
                            conversation_part_ids_appended_as_continuations=conversation_part_ids_appended_as_continuations,
                        )
                    except asyncio.CancelledError as exc:
                        completion_check_error = exc
                    yield await _complete_trace_phase(
                        context,
                        completion_check_phase,
                        result={"turn": ts.turn, "pending": pending_completion_continuation},
                        success=completion_check_error is None,
                        exc=completion_check_error,
                    )
                    if completion_check_error is not None:
                        raise completion_check_error
                if can_recheck_completion and pending_completion_continuation:
                    run_state.turn_budget.record_completion_continuation_recheck(ts.turn)
                    continue
                if pending_completion_continuation:
                    raise RuntimeError("Conversation input arrived after the execution exhausted its turn budget")
                ts.completed = True
                break
            if outcome == TurnOutcome.FAIL:
                return

        if not ts.completed and run_state.turn_budget.is_exhausted(ts.turn):
            if context.cancellation_token and context.cancellation_token.is_set():
                raise OperationCancelled(context.call_id)
            check_current_root_turn()
            if continuations.foreground_join_is_eligible(context, run_state.request_context):
                await continuations.begin_foreground_model_dispatch(context)
            async with contextlib.aclosing(
                self._run_forced_final_turn(context=context, run_state=run_state)
            ) as forced_stream:
                async for event in forced_stream:
                    yield event
            if ts.completed:
                content = {
                    "status": "max_turns_exhausted",
                    "terminal_outcome": "incomplete",
                    "execution_status": "failed",
                    "stop_reason": "max_turns",
                    "truncated": True,
                    "max_turns": run_state.turn_budget.effective_max_turns,
                    "turns": ts.turn,
                }
                yield Event(
                    type=EventType.REFINEMENT,
                    call_id=context.call_id,
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                    content=content,
                    metadata=EventMetadata(
                        content_type="json",
                        show_in_timeline=False,
                        additional_data=content,
                    ),
                    seq=context.next_seq(),
                )

    async def _initial_turn_notices(self, run_state: _RunState, context: ExecutionContext) -> AsyncIterator[Event]:
        if TYPE_CHECKING:
            assert isinstance(self, Agent)

        requested_model = run_state.params.model or self.config.llm_config.get("model")
        resolved_model = run_state.resolved_tenant_model
        notices: list[tuple[SystemEventKind, str, dict[str, str]]] = []
        if self._unloadable_tool_count:
            count = self._unloadable_tool_count
            notice = f"{count} assigned tool{'s' if count != 1 else ''} could not be loaded for this run."
            notices.append((SystemEventKind.ASSIGNED_TOOL_UNAVAILABLE, notice, {}))
        if resolved_model is not None:
            model = resolved_model.model
            if requested_model and requested_model != model:
                notices.append(
                    (
                        SystemEventKind.MODEL_FALLBACK,
                        f"Requested model {requested_model} is unavailable. Using {model}.",
                        {
                            "requested_model": requested_model,
                            "effective_model": model,
                            "fallback_reason": "model_unavailable",
                        },
                    )
                )
            temperature = run_state.params.temperature
            if temperature is None:
                temperature = self.config.llm_config.get("temperature")
            if temperature is not None and temperature_range_error(model, temperature):
                notices.append(
                    (
                        SystemEventKind.MODEL_SETTING_OMITTED,
                        f"{model} does not accept temperature {temperature:g}. Using the model default.",
                        {"effective_model": model, "setting": "temperature"},
                    )
                )
        for kind, notice, metadata in notices:
            built = build_system_event(kind=kind, trigger_display=notice, body=notice, metadata=metadata)
            part_id = f"ctx_{kind.value}_{context.call_id}"
            seq = context.next_seq()
            if context.conversation_id is not None:
                part = await persist_built_system_event(
                    conversation_id=context.conversation_id,
                    part_id=part_id,
                    event=built,
                    parent_call_id=context.parent_call_id,
                    root_call_id=context.root_call_id,
                )
                seq = part.seq
                # System-event insertion owns a later block; all subsequent output
                # must follow that durable notice instead of consuming the old block.
                await adopt_owned_seq_block(context)
            projected = project_system_event_timeline_metadata(built.extra_metadata).metadata
            yield Event(
                type=EventType.REFINEMENT,
                call_id=context.call_id,
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                content={"status": kind.value, "part_id": part_id, **projected},
                metadata=EventMetadata(
                    content_type="json",
                    show_in_timeline=True,
                    additional_data={"status": kind.value, "part_id": part_id, **projected},
                ),
                seq=seq,
            )

    @staticmethod
    def _delegation_resume_state(context: ExecutionContext) -> DelegationResumeState | None:
        if context.parent_call_id is None or context.conversation_id is None:
            return None

        task_id = sub_agent_async_job_id(context.conversation_id, context.call_id)
        state = resumed_delegation(task_id)
        if state is None:
            return None
        claim = current_job_claim()
        if (
            claim is None
            or claim.job_id != task_id
            or claim.token != state.claim_token
            or claim.generation != state.claim_generation
            or (state.executing_agent_id is not None and state.executing_agent_id != get_agent_id())
        ):
            raise PermissionError("Delegated turn-budget resume lost its exact processing invocation")
        return state

    @staticmethod
    async def _checkpoint_delegated_turn_budget(context: ExecutionContext, run_state: _RunState) -> None:
        if context.parent_call_id is None or context.conversation_id is None:
            return

        claim = current_job_claim()
        if claim is None or claim.job_id != sub_agent_async_job_id(context.conversation_id, context.call_id):
            return
        checkpoint = run_state.capture_turn_budget_checkpoint()
        if claim.native_wait_registered.is_set():
            await save_delegation_turn_budget_checkpoint(claim, checkpoint)
        elif claim.operation == "sub_agent_async":
            await save_delegated_turn_checkpoint(
                claim, conversation_id=context.conversation_id, call_id=context.call_id, checkpoint=checkpoint
            )

    async def _reclaimed_scope_parts(self, context: ExecutionContext) -> list[ConversationPartData]:
        """A reclaimed background invocation's own persisted scope, so it resumes instead of starting over.

        A worker that lost its claim may have dispatched children and received
        their notices; rerunning the brief would dispatch the work again. The
        first claim of a job, and every other run, starts from its brief.
        """
        if context.parent_call_id is None or context.conversation_id is None:
            return []

        claim = current_job_claim()
        own_job_id = sub_agent_async_job_id(context.conversation_id, context.call_id)
        if claim is None or claim.job_id != own_job_id or claim.generation < 2:
            return []
        parts = await ConversationService.get_conversation_parts(
            context.conversation_id, parent_call_id=context.call_id, root_call_id=context.root_call_id
        )
        # Fresh writes sort after everything the lost worker persisted.
        await adopt_owned_seq_block(context)
        # A send_and_wait reply already reached the model as its tool result.
        parts = sorted(
            (part for part in parts if not part.extra_metadata.get("reply_consumed_inline")),
            key=lambda part: part.seq,
        )
        last_request_seq = max(
            (part.seq for part in parts if is_execution_request_part_type(part.part_type)), default=-1
        )
        # A streamed candidate is not a completion checkpoint. Keep its durable
        # evidence, but resume the model from the last committed tool round or
        # user input. Tool-associated text and every request/result remain in
        # replay, including requests with an uncertain external outcome.
        return [
            part
            for part in parts
            if part.part_type != "agent_text"
            or part.seq < last_request_seq
            # Nonstream text has no lifecycle status; its explicit final
            # marker is committed together with the complete content.
            or (part.status in {None, "completed"} and part.extra_metadata.get("final_response") is True)
        ]

    @staticmethod
    def _append_conversation_input(
        context: ExecutionContext, part: ConversationPartData, appended_part_ids: set[str]
    ) -> None:
        message: dict[str, Any] = {
            "role": "user",
            "content": part.content,
            INJECTED_CONTINUATION_KEY: True,
            SEQ_KEY: part.seq,
        }
        attach_child_notice_result(message, part)
        stamp_user_message(message, part.started_at, is_event=part.part_type in SYSTEM_EVENT_PART_TYPES)
        context.conversation_history.append(message)
        appended_part_ids.add(part.id)

    async def _emit_turn_retry_backoff(
        self,
        *,
        context: ExecutionContext,
        phase_name: str,
        phase_label: str,
        status_content: dict[str, Any],
        attempt: int,
        backoff_seconds: float,
        error_type: str | None = None,
    ) -> AsyncIterator[Event]:
        if TYPE_CHECKING:
            assert isinstance(self, Agent)

        input_data = {
            "attempt": attempt,
            "backoff_seconds": backoff_seconds,
        }
        if error_type is not None:
            input_data["error_type"] = error_type
        retry_phase = TracePhase.start(context, phase_name, phase_label, input_data=input_data)
        yield retry_phase.start_event()
        yield self._turn_status_event(context, dict(status_content))
        try:
            await await_with_cancellation(
                asyncio.sleep(backoff_seconds),
                cancellation_token=context.cancellation_token,
                call_id=context.call_id,
            )
        except (Exception, asyncio.CancelledError) as exc:
            yield await _complete_trace_phase(context, retry_phase, success=False, exc=exc)
            raise
        yield await _complete_trace_phase(context, retry_phase, result={"attempt": attempt})

    async def _run_turn(
        self,
        *,
        context: ExecutionContext,
        run_state: _RunState,
        conversation_part_ids_appended_as_continuations: set[str],
        final_turn: bool = False,
    ) -> AsyncGenerator[tuple[Event | None, TurnOutcome | None], None]:
        """Run one turn: cancellation/injection check → chat → tools-or-done.

        Yields ``(event, outcome)`` tuples; on every yield at least one
        of the two is non-``None``. Three shapes:

        - Mid-turn delta: ``(event, None)`` — pass-through to the loop
          for client emission.
        - Terminator with no event: ``(None, outcome)`` where
          ``outcome ∈ {CONTINUE, COMPLETED, FAIL}`` — drives the loop
          decision.
        - Terminator with event: ``(error_event, FAIL)`` — the
          empty-no-retry path emits the error event AND signals stop in
          the same yield so the loop forwards the error to the client
          before exiting.
        """

        if TYPE_CHECKING:
            assert isinstance(self, Agent)

        turn = _ModelTurn(
            agent=self,
            context=context,
            run_state=run_state,
            conversation_part_ids_appended_as_continuations=conversation_part_ids_appended_as_continuations,
            final_turn=final_turn,
        )
        async with contextlib.aclosing(turn.check_inputs()) as events:
            async for item in events:
                yield item
        decision = prepare_reply(context, self.config.metadata)
        if decision and decision.declined:
            yield None, TurnOutcome.COMPLETED
            return
        # A candidate stays private until every blocking final-response check
        # approves it. Tool-call preambles are released once the turn is known
        # to be intermediate; opted-in structured previews are provisional and
        # withheld when a blocking response guardrail applies.
        async with contextlib.aclosing(turn.generate()) as events:
            async for item in events:
                yield item
                if item[1] is not None:
                    return
        async with contextlib.aclosing(turn.handle_result()) as events:
            async for item in events:
                yield item
                if item[1] is not None:
                    return

        if turn.turn_result.content:
            async with contextlib.aclosing(turn.assess_content()) as events:
                async for item in events:
                    yield item
            return

        if decision and decision.declined:
            yield None, TurnOutcome.COMPLETED
            return

        # No content, no tool calls — empty response.
        async with contextlib.aclosing(turn.handle_empty_response()) as events:
            async for item in events:
                yield item

    @staticmethod
    async def _supersede_failed_attempt_row(context: ExecutionContext, attempt_start_part_id: str | None) -> None:
        """Retire the durable text row a failed, about-to-be-retried attempt wrote."""
        failed_part_id = context.assistant_message_state_part_id
        if not failed_part_id or failed_part_id == attempt_start_part_id:
            return
        try:
            await ExecutionService.supersede_assistant_message_state(failed_part_id)
        except Exception as cleanup_exc:  # noqa: BLE001 — retry cleanup must not mask the original failure
            logger.warning(
                "Superseding the retried attempt row failed", event="agent.supersede_retry_failed", exc_info=True
            )
            _record_context_error(context, "Agent.supersede retried attempt row", cleanup_exc)
        context.assistant_message_state_part_id = None
        context.assistant_message_state = None

    async def _dispatch_tool_calls(
        self,
        *,
        context: ExecutionContext,
        run_state: _RunState,
        turn_result: ChatTurnResult,
        buffered_events: list[Event],
    ) -> AsyncIterator[Event]:
        """Persist pre-tool segments via outbox, then run the tool executor."""
        if TYPE_CHECKING:
            assert isinstance(self, Agent)

        await self._publish_turn_artifacts(context, turn_result)
        for buffered in buffered_events:
            yield buffered

        await self._persist_pre_tool_segments(run_state=run_state, context=context, turn_result=turn_result)

        tool_call_count = len(turn_result.tool_calls)
        tool_names: list[str] = []
        for call in turn_result.tool_calls:
            function = call.get("function")
            if isinstance(function, dict) and isinstance(function.get("name"), str):
                tool_names.append(function["name"])

        dispatch_phase = TracePhase.start(
            context,
            "dispatch_tool_calls",
            "Dispatch tool calls",
            input_data={"tool_call_count": tool_call_count, "tool_names": tool_names},
        )
        yield dispatch_phase.start_event()
        forwarded_event_count = 0
        runtime_context_messages = self._inject_runtime_context_into_messages(
            messages=[{"role": MessageRole.USER, "content": ""}],
            request_context=run_state.request_context,
            invariants=run_state.injection_invariants,
        )
        try:
            batch_tool_call_ids = {call["id"] for call in turn_result.tool_calls if call.get("id")}
            tool_events = run_state.executor.execute(
                tool_calls=turn_result.tool_calls,
                context=context,
                content=turn_result.content,
                reasoning_content=turn_result.reasoning,
                thinking_blocks=turn_result.thinking_blocks,
                reasoning_provenance=turn_result.reasoning_provenance,
                reasoning_items=turn_result.reasoning_items,
                params=run_state.params,
                request_context=run_state.request_context,
                system_messages=run_state.system_messages,
                runtime_context_messages=runtime_context_messages,
                tools=run_state.tools,
                response_reserve_tokens=(
                    run_state.params.max_tokens
                    if run_state.params.max_tokens is not None
                    else self.config.llm_config.get("max_tokens")
                ),
                # The executor records its internal phases as children of
                # this phase, so the largest span in a turn stops being a
                # single opaque bar.
                trace_parent_call_id=dispatch_phase.call_id,
                turn_budget_checkpoint=run_state.capture_turn_budget_checkpoint(),
            )

            cursor = self._approval_cursor(run_state=run_state, tool_call_count=tool_call_count, context=context)
            if cursor is not None and tool_call_count == 1:
                tool_events = capture_agent_approval_events(tool_events, cursor)
            async for tool_event in tool_events:
                if context.cancellation_token and context.cancellation_token.is_set():
                    # The executor drains the in-flight batch on cancel so every
                    # tool gets a terminal result in history/DB. Keep forwarding
                    # those terminal events for the batch's own tool calls —
                    # dropping them strands the client on a running spinner until a
                    # refresh rehydrates. A batch tool_call_id can carry either
                    # terminal type: plain tools emit Event.error(call_id=tool_call_id)
                    # on cancel, and a sub-agent invoked via ``execute_as_tool`` runs
                    # under ``call_id=tool_call_id`` (sub_agent.py), so its successful
                    # ``Event.end(call_id=tool_call_id)`` also lands on the queue in
                    # verbose mode. Forward both ERROR and END for batch tool_call_ids;
                    # suppress everything else (deltas, progress, nested chatter) the
                    # user no longer needs once the run is cancelled.
                    is_batch_terminal = (
                        tool_event.type in (EventType.ERROR, EventType.END)
                        and tool_event.call_id in batch_tool_call_ids
                    )
                    if not is_batch_terminal:
                        continue
                forwarded_event_count += 1
                yield tool_event
            if context.cancellation_token and context.cancellation_token.is_set():
                raise OperationCancelled(context.call_id)
            if cursor is not None and continuations.foreground_join_is_eligible(context, run_state.request_context):
                await continuations.save_foreground_join(
                    context,
                    cursor.model_copy(update={"turn_budget": run_state.capture_turn_budget_checkpoint()}),
                    batch_tool_call_ids,
                    resumable_catalog=foreground_catalog_is_resumable(self, cursor.selected_tools),
                )
        except (Exception, asyncio.CancelledError, ApprovalDispatchParked) as exc:
            yield await _complete_trace_phase(
                context,
                dispatch_phase,
                result={"tool_call_count": tool_call_count, "forwarded_event_count": forwarded_event_count},
                success=False,
                exc=exc,
            )
            raise
        yield (
            await _complete_trace_phase(
                context,
                dispatch_phase,
                result={"tool_call_count": tool_call_count, "forwarded_event_count": forwarded_event_count},
            )
        )

    async def _persist_pre_tool_segments(
        self, *, run_state: _RunState, context: ExecutionContext, turn_result: ChatTurnResult
    ) -> None:
        if TYPE_CHECKING:
            assert isinstance(self, Agent)

        persist_pre_tool_content = run_state.params.response_format is None

        text_parent = context.call_id if context.parent_call_id else None
        # Outbox both segment writes so they survive a process kill
        # between stream completion and DB commit. ``part_id`` is the
        # idempotency key — handler retries (inline-apply crash, worker
        # re-claim) land on the same row; unique-constraint collision
        # means "already applied," preserving at-least-once delivery
        # without duplicate rows.
        persistence_tasks: list[Awaitable[Any]] = []
        if context.conversation_id and turn_result.reasoning:
            if turn_result.reasoning_start_seq is None:
                await ensure_owned_seq_capacity(context)
                turn_result.reasoning_start_seq = context.next_seq()

            async def _persist_pre_tool_reasoning() -> None:
                outbox_started_at = time.perf_counter()
                try:
                    await enqueue_outbox(
                        HANDLER_RECORD_AGENT_REASONING_SEGMENT,
                        {
                            "conversation_id": context.conversation_id,
                            "call_id": context.call_id,
                            "parent_call_id": text_parent,
                            "root_call_id": context.root_call_id,
                            "content": turn_result.reasoning,
                            "extra_metadata": (
                                {
                                    CITATION_AUTHORITY_METADATA_KEY: (
                                        turn_result.citation_invocation.authority.to_metadata()
                                    )
                                }
                                if turn_result.citation_invocation is not None
                                else {}
                            ),
                            "seq": turn_result.reasoning_start_seq,
                            "started_at": iso_or_none(turn_result.reasoning_started_at),
                            "completed_at": iso_or_none(turn_result.reasoning_completed_at),
                            "part_id": _segment_part_id(context, "pre_tool_reasoning", turn_result.reasoning_start_seq),
                        },
                    )
                finally:
                    record_outbox_enqueue_duration_metric(
                        context,
                        handler_name=HANDLER_RECORD_AGENT_REASONING_SEGMENT,
                        started_at=outbox_started_at,
                    )

            persistence_tasks.append(_persist_pre_tool_reasoning())
        if turn_result.content and persist_pre_tool_content:
            outbox_part_id = _segment_part_id(context, "outbox_text", turn_result.content_start_seq)
            if context.conversation_id:
                persistence_tasks.append(
                    self._complete_or_record_turn_text(
                        context=context,
                        parent_call_id=text_parent,
                        turn_result=turn_result,
                        phase="pre-tool",
                        use_outbox=True,
                        outbox_part_id=outbox_part_id,
                        persistence_required=True,
                    )
                )
        # Preserve the accepted model turn before starting tools with external effects.
        await _await_required_transcript_writes(persistence_tasks)

    def _approval_cursor(
        self, *, run_state: _RunState, tool_call_count: int, context: ExecutionContext
    ) -> AgentApprovalContinuation | None:
        if TYPE_CHECKING:
            assert isinstance(self, Agent)

        cursor = None
        if (
            (
                (foreground_approval_context_is_eligible(run_state.request_context) and tool_call_count == 1)
                or continuations.foreground_join_is_eligible(context, run_state.request_context)
            )
            and context.saved_agent_definition is not None
            and context.initial_seq is not None
        ):
            parent = captured_agent_approval_continuation() if context.parent_call_id is not None else None
            resumed_frame = resumed_foreground_agent_continuation(context)
            selected = sorted(self._tool_names_from_definitions(run_state.tools))
            direct: dict[str, str] = {}
            assignment_owners: dict[str, str] = {}
            for name in selected:
                owner, fingerprints = run_state.executor._tool_assignment_owner(name)
                if owner is not None and fingerprints is not None and name in fingerprints:
                    direct[name] = fingerprints[name]
                    assignment_owners[name] = owner
            relationships = run_state.executor.expected_sub_agent_fingerprints or {}
            selected_children = {
                name: child.config.id
                for name, child in self.sub_agents.items()
                if name in selected and child.config.id in relationships
            }
            root_seq = parent.user_message_seq if parent is not None else run_state.root_user_message_seq
            # Generated capabilities without accepted authority, parallel
            # parents and direct library calls remain live waits.
            if (
                root_seq is not None
                and set(selected).issubset(direct.keys() | selected_children.keys())
                and (
                    context.parent_call_id is None
                    or (parent is not None and parent.invocation.call_id == context.parent_call_id)
                )
            ):
                cursor = AgentApprovalContinuation(
                    request_context=run_state.request_context.to_payload(),
                    parameters=LLM_CALL_OVERRIDES_ADAPTER.dump_python(
                        dataclasses.replace(run_state.params, model=context.active_model), mode="json"
                    ),
                    turn_budget=run_state.capture_turn_budget_checkpoint(),
                    selected_tools=selected,
                    user_message_seq=root_seq,
                    invocation=AgentApprovalInvocation(
                        definition=context.saved_agent_definition,
                        call_id=context.call_id,
                        parent_call_id=context.parent_call_id,
                        depth=context.depth,
                        input_seq=(
                            resumed_frame.invocation.input_seq if resumed_frame is not None else context.initial_seq - 1
                        ),
                        tool_fingerprints=direct,
                        tool_assignment_owners=assignment_owners,
                        sub_agent_ids=selected_children,
                        sub_agent_fingerprints={
                            child_id: relationships[child_id] for child_id in selected_children.values()
                        },
                    ),
                    parent=parent,
                )
        return cursor

        # The tool executor has already passed updated history to the memory manager.

    def _complete_model_turn(
        self, context: ExecutionContext, turn_result: ChatTurnResult, *, turn: int
    ) -> Event | None:
        """Record a completed stream and close the phase handed off by the chat producer."""
        if turn_result.stream_diagnostics:
            diagnostic_history = context.get_custom_metrics().setdefault("llm_stream_diagnostics", [])
            diagnostic_history.append(
                {
                    "turn": turn,
                    "content_characters": len(turn_result.content),
                    "reasoning_characters": len(turn_result.reasoning or ""),
                    "tool_call_count": len(turn_result.tool_calls),
                    "finish_reason": turn_result.finish_reason,
                    **turn_result.stream_diagnostics,
                }
            )
        self._record_turn_finish_reason(context, turn_result.finish_reason)

        phase = turn_result.turn_completion_phase
        if phase is None:
            return None
        end = phase.end_event(context)
        _dispatch_trace_phase_completion(context, end)
        queue_trace_phase_persistence(context, end)
        return end

    async def _retry_pre_output_stream(
        self,
        *,
        context: ExecutionContext,
        run_state: _RunState,
        exc: BaseException,
        streamed_visible_content_to_client: bool,
        turn_stream_started_at: float,
        attempt_start_assistant_part_id: str | None,
        forced_final: bool = False,
    ) -> AsyncIterator[Event]:
        """One retry budget and deadline for ordinary and forced-final model streams."""
        if TYPE_CHECKING:
            assert isinstance(self, Agent)

        ts = run_state.turn_state
        if (
            isinstance(exc, ResponsesPreOutputEOFError)
            and context.cancellation_token is not None
            and context.cancellation_token.is_set()
        ):
            raise OperationCancelled(context.call_id) from exc
        if isinstance(exc, (ResponsesPreOutputEOFError, StreamIdleTimeout)) and exc.provider_accepted:
            # The Responses provider started the generation. An absent public delta does not make a resend safe.
            raise exc
        if isinstance(exc, ResponsesPreOutputEOFError) and exc.__cause__ is not None:
            # Accounting finalization can re-raise the stream error from its own failure.
            raise exc
        if sdk_refuses_retry(exc):
            raise exc
        if streamed_visible_content_to_client:
            raise exc
        now = time.perf_counter()
        if ts.turn_stream_retry_started_at is None:
            ts.turn_stream_retry_started_at = now
        retry_deadline = min(
            turn_stream_started_at + self._llm_timeout,
            ts.turn_stream_retry_started_at + LLM_STREAM_RETRY_MAX_TOTAL,
        )
        cooldown = provider_retry_after_seconds(exc)
        backoff_seconds = cooldown if cooldown is not None else random.uniform(0.25, 0.5) * (ts.turn_stream_retries + 1)
        attempts_used = ts.turn_stream_retries + 1
        attempts_exhausted = ts.turn_stream_retries >= _TURN_STREAM_MAX_RETRIES
        if attempts_exhausted or now + backoff_seconds >= retry_deadline:
            log_provider_retry_exhausted(
                exc,
                owner="agent",
                attempts=attempts_used,
                elapsed_seconds=now - turn_stream_started_at,
                stop_reason="max_attempts" if attempts_exhausted else "retry_budget",
            )
            raise exc
        ts.turn_stream_retries += 1
        logger.warning(
            f"LLM stream failed before visible content on turn {ts.turn}, retrying (attempt {ts.turn_stream_retries})",
            event="agent.turn_stream_retry",
            data={
                "agent": self.name,
                "attempt": ts.turn_stream_retries,
                "error_type": type(exc).__name__,
                "turn": ts.turn,
            },
        )
        await self._supersede_failed_attempt_row(context, attempt_start_assistant_part_id)

        # No public output escaped; reuse this caller's model-attempt slot.
        if forced_final:
            ts.forced_final_attempts -= 1
        else:
            ts.refund_unproductive_turn()
        await self._checkpoint_delegated_turn_budget(context, run_state)
        async for retry_event in self._emit_turn_retry_backoff(
            context=context,
            phase_name="stream_failure_retry",
            phase_label="Retry failed model stream",
            status_content={
                "status": "retrying_stream_failure",
                "stream_failure_attempt": ts.turn_stream_retries,
                "error_type": type(exc).__name__,
            },
            attempt=ts.turn_stream_retries,
            backoff_seconds=backoff_seconds,
            error_type=type(exc).__name__,
        ):
            yield retry_event
        after_backoff = time.perf_counter()
        if after_backoff >= retry_deadline:
            log_provider_retry_exhausted(
                exc,
                owner="agent",
                attempts=attempts_used,
                elapsed_seconds=after_backoff - turn_stream_started_at,
                stop_reason="retry_budget",
            )
            raise exc

    async def _run_forced_final_turn(
        self,
        *,
        context: ExecutionContext,
        run_state: _RunState,
    ) -> AsyncGenerator[Event, None]:
        """Run the forced final turn after max_turns is reached.

        The model has spent its tool budget; this turn asks it to wrap up
        with the work it already has. Tools stay attached so prior tool-call
        history remains valid, while ``tool_choice="none"`` forbids new calls.
        Empty wrap-up responses and pre-output transient failures have bounded
        retries. Exhaustion leaves the run incomplete rather than publishing an
        unvalidated earlier draft.
        """
        ts = run_state.turn_state
        response_format = run_state.params.response_format
        steering = active_turn_system_message(
            "Your tool-calling budget is exhausted. Do not attempt further tool calls. "
            + _forced_final_wrap_up_directive(response_format, run_state.request_context.agent_invocation_mode)
        )
        original_messages = {id(message) for message in context.conversation_history}
        context.conversation_history.append(steering)
        if ts.forced_final_attempt_limit == 0:
            ts.forced_final_attempt_limit = (
                1
                + _EMPTY_RESPONSE_MAX_RETRIES
                + run_state.turn_budget.response_guardrail_extension_limit
                + ts.generation_repairs_remaining
            )
        # The final turn uses the ordinary candidate, retry and persistence path.
        # Only its admission budget and permission to call tools differ.
        ts.empty_response_retries = ts.forced_final_empty_retries
        ts.response_guardrail_attempts = ts.forced_final_guardrail_retries
        try:
            while ts.forced_final_attempts < ts.forced_final_attempt_limit:
                ts.forced_final_attempts += 1
                outcome = TurnOutcome.CONTINUE
                terminal_error = False
                async with contextlib.aclosing(
                    self._run_turn(
                        context=context,
                        run_state=run_state,
                        conversation_part_ids_appended_as_continuations=set(),
                        final_turn=True,
                    )
                ) as turn_stream:
                    async for event, turn_outcome in turn_stream:
                        if event is not None:
                            terminal_error = terminal_error or event.type == EventType.ERROR
                            yield event
                        if turn_outcome is not None:
                            outcome = turn_outcome
                ts.forced_final_empty_retries = ts.empty_response_retries
                ts.forced_final_guardrail_retries = ts.response_guardrail_attempts
                await self._checkpoint_delegated_turn_budget(context, run_state)
                if outcome is TurnOutcome.COMPLETED:
                    ts.completed = True
                    return
                if outcome is TurnOutcome.FAIL:
                    if terminal_error:
                        return
                    break
        finally:
            context.conversation_history[:] = [
                message
                for message in context.conversation_history
                if id(message) in original_messages or not message.get(ACTIVE_TURN_RUNTIME_CONTEXT_KEY)
            ]

        yield Event.error(
            call_id=context.call_id,
            error_message=(
                f"Maximum conversation turns ({run_state.turn_budget.effective_max_turns}) "
                "reached without a final response."
            ),
            error_type="MaxTurnsExhaustedError",
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            seq=context.next_seq(),
            metadata=dataclasses.replace(
                context.metadata or EventMetadata(),
                additional_data={
                    **(context.metadata.additional_data if context.metadata else {}),
                    "terminal_outcome": "incomplete",
                    "execution_status": "failed",
                    "stop_reason": "max_turns",
                    "truncated": True,
                    "max_turns": run_state.turn_budget.effective_max_turns,
                    "turns": run_state.turn_state.turn,
                },
            ),
        )

    @staticmethod
    def _record_forced_final_dropped_tool_calls(context: ExecutionContext, tool_calls: list[dict[str, Any]]) -> None:
        """Surface tool calls the model emitted on the forced-final wrap-up turn.

        The wrap-up turn runs with ``tool_choice="none"`` because the tool
        budget is exhausted; it exists to force a final prose answer. A
        provider that ignores ``tool_choice="none"`` and returns tool calls
        anyway has those calls discarded by design — they are never
        dispatched. Discarding them silently hides model-intended work, so
        record the dropped call names on the run's custom metrics (surfaced on
        the END event) alongside an error log, making the loss observable.
        """
        dropped_names = [
            name
            for tool_call in tool_calls
            if isinstance(name := (tool_call.get("function") or {}).get("name"), str) and name
        ]
        logger.error(
            'Forced final turn returned tool calls despite tool_choice="none"; discarding them.',
            event="agent.forced_final.dropped_tool_calls",
            data={"count": len(tool_calls), "tool_names": dropped_names},
        )
        existing = context.get_custom_metrics().get("forced_final_dropped_tool_calls", [])
        if not isinstance(existing, list):
            existing = []
        existing.extend(dropped_names)
        context.add_custom_metric("forced_final_dropped_tool_calls", existing)

    @staticmethod
    def _record_turn_finish_reason(context: ExecutionContext, finish_reason: str | None) -> None:
        """Record provider finish reasons from each LLM turn on run metrics."""
        if finish_reason is None or finish_reason == "":
            return
        existing = context.get_custom_metrics().get("llm_finish_reason_counts", {})
        finish_reason_counts = dict(existing) if isinstance(existing, dict) else {}
        finish_reason_counts[finish_reason] = finish_reason_counts.get(finish_reason, 0) + 1
        context.add_custom_metric("llm_finish_reason_counts", finish_reason_counts)
        context.add_custom_metric("last_llm_finish_reason", finish_reason)

    @staticmethod
    def _record_final_finish_reason(context: ExecutionContext, finish_reason: str | None) -> None:
        if finish_reason is None or finish_reason == "":
            return
        context.add_custom_metric("final_llm_finish_reason", finish_reason)
        context.add_custom_metric("final_response_truncated", finish_reason == "length")

    @staticmethod
    def _response_length_limit_event(context: ExecutionContext) -> Event:
        # Mirrors the existing retrying_empty_response REFINEMENT status shape.
        content: dict[str, Any] = {
            "status": "response_length_limit_reached",
            "terminal_outcome": "incomplete",
            "execution_status": "failed",
            "stop_reason": "max_tokens",
            "finish_reason": "length",
            "truncated": True,
            "call_id": context.call_id,
        }
        if context.conversation_id is not None:
            content["conversation_id"] = context.conversation_id
        return Event(
            type=EventType.REFINEMENT,
            call_id=context.call_id,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            content=content,
            metadata=EventMetadata(
                content_type="json",
                show_in_timeline=False,
                additional_data=content,
            ),
            seq=context.next_seq(),
        )


@dataclasses.dataclass(eq=False, repr=False)
class _ModelTurn:
    """Track the private response candidate and decide whether the turn can finish."""

    agent: "Agent"
    context: ExecutionContext
    run_state: _RunState
    conversation_part_ids_appended_as_continuations: set[str]
    final_turn: bool

    async def check_inputs(self) -> AsyncGenerator[tuple[Event | None, TurnOutcome | None], None]:
        self.ts = self.run_state.turn_state

        if self.context.cancellation_token and self.context.cancellation_token.is_set():
            raise OperationCancelled(self.context.call_id)
        if not self.final_turn:
            self.ts.turn += 1
        await self.agent._checkpoint_delegated_turn_budget(self.context, self.run_state)

        should_check_inputs = bool(self.context.conversation_id) and not self.run_state.is_blocking_sub_agent
        if self.run_state.is_blocking_sub_agent:
            self.context.add_custom_metric("pending_injections_blocking_skip", True)
        if should_check_inputs and self.ts.turn == 1 and self.run_state.skip_initial_pending_injection_check:
            self.context.add_custom_metric("pending_injections_initial_skip", True)
            should_check_inputs = False

        if should_check_inputs:
            input_phase = TracePhase.start(
                self.context, "check_pending_inputs", "Check pending messages", input_data={"turn": self.ts.turn}
            )
            yield input_phase.start_event(), None
            incoming_parts = []
            input_error: BaseException | None = None
            try:
                incoming_parts = await self.agent._pending_conversation_inputs(
                    self.context, self.conversation_part_ids_appended_as_continuations
                )
                for part in incoming_parts:
                    self.agent._append_conversation_input(
                        self.context, part, self.conversation_part_ids_appended_as_continuations
                    )
                if self.context.conversation_id is not None:
                    record_input_receipts(self.context.conversation_id, self.context.conversation_history)
            except (asyncio.CancelledError, RootTurnAuthorityLost, RootTurnAuthorityUnavailable) as exc:
                input_error = exc
            except Exception as exc:  # noqa: BLE001 — record the failed boundary read in the trace
                input_error = exc
                runtime_events.log_pending_message_check_failed(
                    logger, self.context.conversation_id, redact_text(str(exc)), exc_info=True
                )
            yield (
                await _complete_trace_phase(
                    self.context,
                    input_phase,
                    result={"turn": self.ts.turn, "input_count": len(incoming_parts)},
                    success=input_error is None,
                    exc=input_error,
                ),
                None,
            )
            if input_error is not None:
                raise input_error
            if incoming_parts:
                # Incoming rows own newer seqs; every agent replies from a fresh owned block.
                await adopt_owned_seq_block(self.context)

        turn_continuation_phase = None
        if (
            self.context.parent_call_id is None
            and self.context.conversation_id
            and self.run_state.root_user_message_seq is not None
        ):
            turn_continuation_phase = TracePhase.start(
                self.context, "check_turn_continuations", "Check turn continuations", input_data={"turn": self.ts.turn}
            )
            yield turn_continuation_phase.start_event(), None

        # Root scope: deliver user-authored events that landed mid-turn. The
        # root history is rebuilt once at setup, so without this rail a sidebar
        # plan/table action, or the answer to a non-blocking question, made while
        # the agent is working is invisible until the next user message — and
        # the agent can semantically revert an action ("the plan state drifted
        # again … so I'm closing it"). We read the registry's mid-turn deliverable
        # system events appended past the root user-message seq and append them
        # as user-role continuations, exactly as sub-agent injections are
        # appended above, so hydration/compaction handle them.
        turn_continuation_error: BaseException | None = None
        if (
            self.context.parent_call_id is None
            and self.context.conversation_id
            and self.run_state.root_user_message_seq is not None
        ):
            try:
                root_user_event_parts = await ConversationService.get_root_deliverable_system_event_parts_after_seq(
                    conversation_id=self.context.conversation_id,
                    after_seq=self.run_state.root_user_message_seq,
                    trigger_types=ROOT_MID_TURN_DELIVERY_TRIGGER_TYPES,
                    exclude_part_ids=self.conversation_part_ids_appended_as_continuations,
                )
                delivered_question_answer_part_ids: list[str] = []
                for part in root_user_event_parts:
                    self.agent._append_conversation_input(
                        self.context, part, self.conversation_part_ids_appended_as_continuations
                    )
                    if part.extra_metadata.get("trigger_type") == SystemEventTriggerType.QUESTION_ANSWERED.value:
                        delivered_question_answer_part_ids.append(part.id)
                if delivered_question_answer_part_ids:
                    # The run now owns reconciling these answers; the after-turn
                    # follow-up reads this stamp and stands down.
                    assert self.context.root_call_id is not None
                    await mark_nonblocking_question_answers_delivered(
                        answer_part_ids=delivered_question_answer_part_ids,
                        root_call_id=self.context.root_call_id,
                    )
            except (asyncio.CancelledError, RootTurnAuthorityLost, RootTurnAuthorityUnavailable) as exc:
                turn_continuation_error = exc
            except Exception as exc:  # noqa: BLE001 — close the trace before propagating
                turn_continuation_error = exc
                logger.warning(
                    "Mid-turn root user-event delivery failed",
                    event="agent.artifact_action_delivery.failed",
                    data={
                        "conversation_id": self.context.conversation_id,
                        "call_id": self.context.call_id,
                        "error": str(exc),
                    },
                    exc_info=True,
                )

        if turn_continuation_phase is not None:
            yield (
                await _complete_trace_phase(
                    self.context,
                    turn_continuation_phase,
                    result={"turn": self.ts.turn},
                    success=turn_continuation_error is None,
                    exc=turn_continuation_error,
                ),
                None,
            )
            if turn_continuation_error is not None:
                raise turn_continuation_error

    async def generate(self) -> AsyncGenerator[tuple[Event | None, TurnOutcome | None], None]:
        self.response_format = self.run_state.params.response_format
        self.has_response_format = self.response_format is not None
        self.response_guardrails = self.run_state.guardrail_execution_plan.response_blocking
        has_private_final_candidate = self.final_turn or self.has_response_format or bool(self.response_guardrails)
        will_gate_response = bool(self.response_guardrails)
        preview = (
            self.has_response_format
            and not self.final_turn
            and not will_gate_response
            and self.context.parent_call_id is None
            and self.run_state.request_context.structured_preview
        )
        preview_id = None
        self.buffered_events: list[Event] = []
        streamed_visible_content_to_client = False
        attempt_start_assistant_part_id = self.context.assistant_message_state_part_id

        self.pending_result: ChatTurnResult | None = None
        with _agent_start_span(
            "agent.turn",
            resource=self.agent.name,
            tags={"turn": self.ts.turn, "agent.name": self.agent.name},
        ):
            turn_params = self.run_state.params
            if self.final_turn or self.ts.response_guardrail_attempts or self.ts.generation_repair_attempts:
                turn_params = dataclasses.replace(turn_params, tool_choice="none")
            # Rejected final candidates must not survive a crash as visible
            # checkpoints. Persist only after response-format and blocking
            # guardrail checks approve the candidate.
            turn_budget_note = append_turn_budget_note(
                self.context, self.run_state, turn_params, self.agent.config.max_turns
            )
            turn_stream_started_at = self.ts.turn_stream_started_at
            if turn_stream_started_at is None:
                turn_stream_started_at = time.perf_counter()
                self.ts.turn_stream_started_at = turn_stream_started_at
            try:
                try:
                    turn_stream = self.agent._turn_steps.model_turn(
                        ModelTurnRequest(
                            context=self.context,
                            durable_stream=not has_private_final_candidate,
                            params=turn_params,
                            request_context=self.run_state.request_context,
                            system_messages=self.run_state.system_messages,
                            tools=self.run_state.tools,
                            injection_invariants=self.run_state.injection_invariants,
                            allowed_artifact_types=self.run_state.allowed_artifact_types,
                            resolved_tenant_model=self.run_state.resolved_tenant_model,
                            context_usage_snapshot_tasks=self.run_state.context_usage_snapshot_tasks,
                        ),
                        self.agent._run_model_turn_request,
                    )
                    async with contextlib.aclosing(turn_stream) as owned_stream:
                        async for event, result in owned_stream:
                            if event is not None:
                                if self.has_response_format and _is_client_visible_content_delta(event):
                                    if preview and isinstance(event.content, str):
                                        # A new generation (tool continuation or format repair) replaces the draft.
                                        if preview_id is None:
                                            preview_id = event.seq
                                        yield (
                                            dataclasses.replace(
                                                event,
                                                metadata=(event.metadata or EventMetadata()).with_content_type(
                                                    STRUCTURED_PREVIEW_CONTENT_TYPE
                                                ),
                                                content={
                                                    "type": STRUCTURED_PREVIEW_CONTENT_TYPE,
                                                    "generation": preview_id,
                                                    "fragment": event.content,
                                                },
                                            ),
                                            None,
                                        )
                                elif will_gate_response or (
                                    self.final_turn and _is_client_visible_content_delta(event)
                                ):
                                    self.buffered_events.append(event)
                                else:
                                    if _is_client_visible_content_delta(event):
                                        streamed_visible_content_to_client = True
                                    yield event, None
                            if result is not None:
                                self.pending_result = result
                finally:
                    remove_turn_budget_note(context=self.context, note=turn_budget_note)
            except (StreamIdleTimeout, ResponsesPreOutputEOFError, *interactive_retryable_errors()) as exc:
                async for retry_event in self.agent._retry_pre_output_stream(
                    context=self.context,
                    run_state=self.run_state,
                    exc=exc,
                    streamed_visible_content_to_client=streamed_visible_content_to_client,
                    turn_stream_started_at=turn_stream_started_at,
                    attempt_start_assistant_part_id=attempt_start_assistant_part_id,
                    forced_final=self.final_turn,
                ):
                    yield retry_event, None
                yield None, TurnOutcome.CONTINUE
                return
            except ArtifactPresentationContractError as exc:
                # The model presented an artifact the run cannot resolve. Like a
                # rejected final candidate, the reply is discarded and the model
                # gets the error as feedback — once; a second violation fails.
                if self.ts.artifact_contract_repaired:
                    raise
                self.ts.artifact_contract_repaired = True
                await self.agent._supersede_failed_attempt_row(self.context, attempt_start_assistant_part_id)
                if self.final_turn:
                    self.ts.forced_final_attempts -= 1
                else:
                    self.ts.refund_unproductive_turn()
                await self.agent._checkpoint_delegated_turn_budget(self.context, self.run_state)
                self.context.conversation_history.append(
                    active_turn_system_message(
                        f"Your reply was not delivered: {exc} "
                        + (
                            "Remove the unresolved artifact reference and reply again."
                            if self.final_turn
                            else "Use a returned reference for an existing artifact or emit the specified XML "
                            "for new content. Remove unresolved references and reply again."
                        )
                    )
                )
                yield (
                    self.agent._turn_status_event(
                        self.context,
                        {
                            "status": "repairing_artifact_contract",
                            "error_type": type(exc).__name__,
                            RESULT_SEGMENT_DISCARD_KEY: self.context.call_id,
                        },
                    ),
                    None,
                )
                yield None, TurnOutcome.CONTINUE
                return

    async def handle_result(self) -> AsyncGenerator[tuple[Event | None, TurnOutcome | None], None]:
        if self.pending_result is None:
            raise RuntimeError("_process_chat_turn ended without yielding a ChatTurnResult")
        self.turn_result = self.pending_result
        completion_event = self.agent._complete_model_turn(self.context, self.turn_result, turn=self.ts.turn)
        if completion_event is not None:
            yield completion_event, None

        # The turn produced output (tool calls or content), so any earlier empty
        # blips were transient. Reset the counter; otherwise the lifetime cap
        # accumulates across a healthy long run and kills it on the ~3rd blip.
        if self.turn_result.tool_calls or self.turn_result.content:
            self.ts.empty_response_retries = 0
            self.ts.turn_stream_retries = 0
            self.ts.turn_stream_started_at = None
            self.ts.turn_stream_retry_started_at = None
            if self.run_state.params.tool_choice not in (None, "auto"):
                self.run_state.params = dataclasses.replace(self.run_state.params, tool_choice=None)

        if self.ts.response_guardrail_attempts and self.turn_result.tool_calls:
            yield _response_guardrail_evaluation_error_event(self.context), TurnOutcome.FAIL
            return

        if self.final_turn and self.turn_result.generation_feedback is not None:
            yield _generated_content_validation_error_event(self.context), TurnOutcome.FAIL
            return

        if self.final_turn and self.turn_result.tool_calls:
            self.agent._record_forced_final_dropped_tool_calls(self.context, self.turn_result.tool_calls)
            await self.agent._discard_candidate_response(context=self.context, turn_result=self.turn_result)
            # Mixed text and a forbidden call cannot attest to completed work.
            yield None, TurnOutcome.FAIL
            return

        if self.ts.generation_repair_attempts and self.turn_result.tool_calls:
            await self.agent._discard_candidate_response(context=self.context, turn_result=self.turn_result)
            yield _generated_content_validation_error_event(self.context), TurnOutcome.FAIL
            return

        if self.turn_result.generation_feedback is not None:
            logger.warning(
                "Generated artifact failed validation",
                event="agent.artifact_validation_failed",
                data={"turn": self.ts.turn, "call_id": self.context.call_id},
            )
            # ``_process_chat_turn`` withdrew the response and appended its validation
            # result. Tool calls the response carried are not dispatched: they could act
            # on content that failed validation, and the model decides again with the
            # result in view. The round counts against the ordinary turn budget.
            await self.agent._checkpoint_delegated_turn_budget(self.context, self.run_state)
            yield None, TurnOutcome.CONTINUE
            return

        if self.turn_result.tool_calls:

            def _default_tool_calls(request: ToolCallsRequest) -> AsyncIterator[Event]:
                return self.agent._dispatch_tool_calls(
                    context=request.context,
                    run_state=self.run_state,
                    turn_result=request.turn_result,
                    buffered_events=self.buffered_events,
                )

            async for event in self.agent._turn_steps.tool_calls(
                ToolCallsRequest(context=self.context, turn_result=self.turn_result),
                _default_tool_calls,
            ):
                yield event, None
            yield None, TurnOutcome.CONTINUE
            return

    async def assess_content(self) -> AsyncGenerator[tuple[Event | None, TurnOutcome | None], None]:
        assessment = None
        assessment_phase = TracePhase.start(
            self.context,
            "assess_final_response",
            "Assess final response",
            input_data={"turn": self.ts.turn},
        )
        yield assessment_phase.start_event(), None
        try:
            async for assessment_event, assessment_result in self.agent._assess_final_candidate(
                context=self.context,
                run_state=self.run_state,
                turn_result=self.turn_result,
                response_format=self.response_format,
                response_guardrails=self.response_guardrails,
                response_guardrail_attempts=self.ts.response_guardrail_attempts,
            ):
                if assessment_event is not None:
                    yield assessment_event, None
                if assessment_result is not None:
                    assessment = assessment_result
        except (Exception, asyncio.CancelledError) as exc:
            yield await _complete_trace_phase(self.context, assessment_phase, success=False, exc=exc), None
            raise
        yield await _complete_trace_phase(self.context, assessment_phase), None
        if assessment is None:
            raise RuntimeError("Final candidate assessment did not return a result")
        self.ts.response_guardrail_attempts = assessment.response_guardrail_attempts
        if assessment.terminal_event is not None:
            yield assessment.terminal_event, TurnOutcome.FAIL
            return
        if assessment.feedback is not None:
            if self.response_guardrails or assessment.generation_rejected:
                # A trailing assistant draft becomes a completion prefix on providers such as Anthropic.
                self.context.conversation_history.append(
                    {
                        "role": MessageRole.USER,
                        "content": "Rewrite this rejected draft according to the validation feedback:\n"
                        + self.turn_result.content,
                        ACTIVE_TURN_RUNTIME_CONTEXT_KEY: True,
                    }
                )
            self.context.conversation_history.append(active_turn_system_message(assessment.feedback))
            if assessment.generation_rejected:
                if not self.final_turn:
                    self.ts.refund_unproductive_turn()
                await self.agent._checkpoint_delegated_turn_budget(self.context, self.run_state)
            elif not self.final_turn:
                self.run_state.turn_budget.grant_response_guardrail_extension()
            yield None, TurnOutcome.CONTINUE
            return

        await self.agent._publish_turn_artifacts(self.context, self.turn_result)
        for buffered in self.buffered_events:
            yield buffered, None
        persist_phase = TracePhase.start(
            self.context,
            "persist_forced_final_response" if self.final_turn else "persist_final_response",
            "Persist forced final response" if self.final_turn else "Persist final response",
            input_data={
                "final": True,
            },
        )
        yield persist_phase.start_event(), None
        final_response_event = (
            _build_final_response_delta(self.context, self.turn_result) if self.has_response_format else None
        )
        try:
            await self.agent._persist_final_assistant_turn(
                context=self.context,
                run_state=self.run_state,
                turn_result=self.turn_result,
                phase_text="final_no_tools" if self.final_turn else "final",
                phase_reasoning="final_no_tools_reasoning" if self.final_turn else "final_reasoning",
                is_final=True,
            )
        except Exception as exc:
            yield await _complete_trace_phase(self.context, persist_phase, success=False, exc=exc), None
            raise
        if final_response_event is not None:
            yield final_response_event, None
        self.agent._record_final_finish_reason(self.context, self.turn_result.finish_reason)
        if self.turn_result.finish_reason == "length":
            yield self.agent._response_length_limit_event(self.context), None
        yield (
            await _complete_trace_phase(
                self.context,
                persist_phase,
                result={
                    "content_characters": len(self.turn_result.content),
                    "reasoning_characters": len(self.turn_result.reasoning or ""),
                },
            ),
            None,
        )
        self.agent._schedule_background_response_guardrails(
            content=_public_turn_content(self.turn_result),
            context=self.context,
            run_state=self.run_state,
        )
        yield None, TurnOutcome.COMPLETED
        return

    async def handle_empty_response(self) -> AsyncGenerator[tuple[Event | None, TurnOutcome | None], None]:
        if self.ts.empty_response_retries < _EMPTY_RESPONSE_MAX_RETRIES:
            self.ts.empty_response_retries += 1
            runtime_events.log_agent_response_empty_retry(logger, self.ts.turn, self.ts.empty_response_retries)
            # ``ts.turn`` was incremented at the top of this method before the
            # LLM call. An empty response made zero progress, so roll the
            # increment back: the next loop iteration re-increments to the
            # same number and the retry reuses this budget slot instead of
            # silently consuming one of the user's ``max_turns``.
            if not self.final_turn:
                self.ts.refund_unproductive_turn()
            await self.agent._checkpoint_delegated_turn_budget(self.context, self.run_state)
            backoff_seconds = _empty_response_retry_backoff(self.ts.empty_response_retries)
            async for retry_event in self.agent._emit_turn_retry_backoff(
                context=self.context,
                phase_name="empty_response_retry",
                phase_label="Retry empty model response",
                status_content=_empty_response_retry_status_content(self.ts.empty_response_retries),
                attempt=self.ts.empty_response_retries,
                backoff_seconds=backoff_seconds,
            ):
                yield retry_event, None
            yield None, TurnOutcome.CONTINUE
            return

        if self.final_turn:
            yield None, TurnOutcome.FAIL
            return

        model_name = self.run_state.params.model or self.agent.config.llm_config.get("model", "unknown")
        error_msg = (
            f"LLM returned neither content nor tool calls on turn {self.ts.turn}. "
            f"This indicates an LLM service or configuration issue. Model: {model_name}"
        )
        yield (
            Event.error(
                call_id=self.context.call_id,
                error_message=error_msg,
                error_type="LLMEmptyResponseError",
                parent_call_id=self.context.parent_call_id,
                root_call_id=self.context.root_call_id,
                seq=self.context.next_seq(),
                metadata=_stream_diagnostics_metadata(
                    self.context,
                    self.context.get_custom_metrics().get("llm_stream_diagnostics", []),
                ),
            ),
            TurnOutcome.FAIL,
        )
