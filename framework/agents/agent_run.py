"""Resolve the agent run settings, prepare its context and manage run-level metrics."""

import asyncio
from collections.abc import AsyncGenerator
import contextlib
import dataclasses
from datetime import datetime
import functools
import sys
import time
from typing import TYPE_CHECKING, Any

from framework.agents._models import (
    TurnState,
    _RunState,
)
from framework.agents.approval_selection import require_selected_foreground_approval_tools
from framework.agents.hydration_retention import evict_tool_results_at_turn_start
from framework.agents.latency_stages import build_latency_stage_summary_ms
from framework.agents.tool_dispatch import _record_context_error
from framework.agents.tool_executor import ToolExecutor
from framework.agents.turn_diagnostics import (
    _complete_trace_phase,
    _dispatch_trace_phase_completion,
    _mark_run_llmobs_error,
    _record_request_context_custom_metrics,
)
from framework.agents.turn_response import _record_blocking_guardrail_evaluation
from framework.batch.child_notice_receipts import record_input_receipts
from framework.cancellation import OperationCancelled
from framework.context.message_roles import (
    USER_TURN_STARTED_AT_KEY,
    MessageRole,
)
from framework.context.saved_agent_definition import SavedAgentDefinition
from framework.context.tool_context import (
    get_auth_principal,
    get_tenant_id,
)
from framework.conversations.history_reads import attach_child_notice_result
from framework.conversations.history_rebuilder import (
    build_sub_agent_scoped_history,
    resolve_user_turn_started_at,
)
from framework.database.base import ConversationPartData
from framework.database.child_notice_receipts import is_root_receipt
from framework.evals.reference import eval_environment_now
from framework.execution.approval_dispatch import ApprovalDispatchParked
from framework.execution.background_errors import BackgroundTurnDeferred
from framework.execution.delegation_events import DelegationParked
from framework.execution.recording import ExecutionService
from framework.execution.root_turn_authority import detached_root_turn
from framework.execution.runtime_context import AgentInvocationMode, RuntimeContext
from framework.execution.scoped_runtime import effective_memory_policy
from framework.execution.trace_phases import (
    TracePhase,
    TracePhaseRecorder,
    trace_phase_events_from_exception,
)
from framework.execution_contract import (
    ExecutionType,
    terminal_outcome_from_metadata,
)
from framework.guardrails.constants import GuardrailEvaluationStatus
from framework.guardrails.execution import (
    GuardrailEvaluation,
    GuardrailExecutionPlan,
    evaluate_guardrails,
    resolve_guardrail_execution_plan,
)
from framework.guardrails.parsing import guardrail_conversation_context
from framework.guardrails.prompt_block import resolve_prompt_guardrail_turn
from framework.knowledge import delegated_retrieval
from framework.llm.context_snapshot import attach_context_usage_snapshot
from framework.llm.model_registry import normalize_supported_model_id, supports_vision
from framework.llm.reasoning import ReasoningConfig
from framework.llm.tenant_resolution import ResolvedTenantModel, resolve_tenant_model, resolve_vision_model
from framework.model_requests.message_seq import SEQ_KEY
from framework.model_requests.response_formats import (
    ResponseFormat,
    validate_response_format,
)
from framework.models.call_overrides import LLMCallOverrides
from framework.models.executable import (
    Event,
    EventType,
    ExecutionContext,
    ExecutionMetrics,
)
from framework.models.turn_budget import parse_turn_budget_checkpoint
from framework.observability import runtime_events
from framework.observability.enhanced_logger import get_logger
from framework.observability.llmobs import (
    annotate_llmobs_span,
    mark_llmobs_span_error,
    resolve_ml_app,
    start_llmobs_span,
)
from framework.security.redaction import redact_text
from framework.tools.foreground_approvals import resumed_foreground_turn_budget
from framework.utils.async_tasks import fire_and_forget
from framework.utils.retrieval_mode import resolve_retrieval_mode
from framework.vision.image_parts import count_attachment_images

if TYPE_CHECKING:
    from framework.agents.agent import Agent

logger = get_logger()


class _PromptGuardrailError(RuntimeError):
    def __init__(self, error_type: str, message: str, *, evaluation: GuardrailEvaluation | None = None) -> None:
        self.error_type = error_type
        self.evaluation = evaluation
        super().__init__(message)


class AgentRunMixin:
    """Own the lifetime of one run across all of its model and tool turns."""

    async def _do(
        self,
        input: str,
        context: ExecutionContext,
        max_turns: int | None = None,
        model: str | None = None,
        temperature: float | None = None,
        max_tokens: int | None = None,
        top_p: float | None = None,
        frequency_penalty: float | None = None,
        presence_penalty: float | None = None,
        response_format: dict[str, Any] | None = None,
        verbosity: str | None = None,
        reasoning: ReasoningConfig | None = None,
        include_reasoning: bool | None = None,
        reasoning_summary: str | None = None,
        show_reasoning: bool | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        selected_tools: list[str] | None = None,
        request_context: RuntimeContext | None = None,
        history_preloaded: bool = False,
        user_turn_started_at: datetime | None = None,
        child_notice_input: ConversationPartData | None = None,
        skip_initial_pending_injection_check: bool = False,
        is_blocking_sub_agent: bool = False,
        guardrail_execution_plan: GuardrailExecutionPlan | None = None,
        prompt_background_job_scheduled: bool = False,
        guardrail_run_id: str | None = None,
        guardrail_user_prompt: str | None = None,
        **kwargs,  # noqa: ARG002
    ) -> AsyncGenerator[Event, None]:
        """Main agent orchestration: thin wrapper that wires together the
        per-stage helpers — request-context prep, the per-turn loop, the
        forced no-tools final turn, and final metric emission. The per-turn
        lifecycle (chat → tools-or-done) lives in ``_run_turn``;
        the loop in ``_run_turn_loop``.

        Endpoint-fast-path flags (skip the work the endpoint already did):
          - ``history_preloaded`` skips the DB history rebuild when the
            endpoint loaded history upstream (each message carries its
            ``_seq`` directly).
        """
        if TYPE_CHECKING:
            assert isinstance(self, Agent)

        if request_context is None:
            # Direct programmatic runs have no resolved memory consent.
            request_context = RuntimeContext(agent_invocation_mode=AgentInvocationMode.DIRECT, memory_enabled=False)
        self._ensure_initialized()
        execution_start = time.perf_counter()

        self._bind_agent_context()

        try:
            _ = self.llm_service
        except (ConnectionError, RuntimeError, ValueError) as e:
            yield Event.error(
                call_id=context.call_id,
                error_message=f"LLM service not available for agent '{self.name}': {str(e)}. "
                "Cannot process conversations. Ensure services are initialized.",
                error_type="ServiceUnavailableError",
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                seq=context.next_seq(),
                metadata=context.metadata,
            )
            return

        self._validate_selected_tool_filter_entries(selected_tools)

        try:
            run_state = await self._prepare_run(
                input=input,
                context=context,
                execution_start=execution_start,
                max_turns=max_turns,
                model=model,
                temperature=temperature,
                max_tokens=max_tokens,
                top_p=top_p,
                frequency_penalty=frequency_penalty,
                presence_penalty=presence_penalty,
                response_format=response_format,
                verbosity=verbosity,
                reasoning=reasoning,
                include_reasoning=include_reasoning,
                reasoning_summary=reasoning_summary,
                show_reasoning=show_reasoning,
                tool_choice=tool_choice,
                selected_tools=selected_tools,
                request_context=request_context,
                history_preloaded=history_preloaded,
                user_turn_started_at=user_turn_started_at,
                child_notice_input=child_notice_input,
                skip_initial_pending_injection_check=skip_initial_pending_injection_check,
                is_blocking_sub_agent=is_blocking_sub_agent,
                guardrail_execution_plan=guardrail_execution_plan,
                prompt_background_job_scheduled=prompt_background_job_scheduled,
                guardrail_run_id=guardrail_run_id,
                guardrail_user_prompt=guardrail_user_prompt,
            )
        except _PromptGuardrailError as exc:
            for trace_event in trace_phase_events_from_exception(exc):
                _dispatch_trace_phase_completion(context, trace_event)
                yield trace_event
            if exc.evaluation is not None:
                yield await self._publish_guardrail_block(context, exc.evaluation)
                return
            yield Event.error(
                call_id=context.call_id,
                error_message=str(exc),
                error_type=exc.error_type,
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                seq=context.next_seq(),
                metadata=context.metadata,
            )
            return
        except asyncio.CancelledError as exc:
            for trace_event in trace_phase_events_from_exception(exc):
                _dispatch_trace_phase_completion(context, trace_event)
                yield trace_event
            raise
        except Exception as exc:
            for trace_event in trace_phase_events_from_exception(exc):
                _dispatch_trace_phase_completion(context, trace_event)
                yield trace_event
            raise

        try:
            for trace_event in run_state.trace_events:
                _dispatch_trace_phase_completion(context, trace_event)
                yield trace_event
        except BaseException as exc:
            if not isinstance(
                exc,
                (OperationCancelled, asyncio.CancelledError, GeneratorExit, DelegationParked, ApprovalDispatchParked),
            ):
                _mark_run_llmobs_error(run_state, exc)
            self._close_llmobs_span(context=context, run_state=run_state)
            raise

        try:
            if run_state.turn_budget.enabled and not run_state.turn_state.completed:
                async with contextlib.aclosing(
                    self._run_turn_loop(context=context, run_state=run_state)
                ) as owned_stream:
                    async for event in owned_stream:
                        _record_turn_error(event, context, run_state)
                        yield event
        except BaseException as exc:
            if not isinstance(
                exc,
                (
                    OperationCancelled,
                    asyncio.CancelledError,
                    GeneratorExit,
                    ApprovalDispatchParked,
                    BackgroundTurnDeferred,
                ),
            ):
                _mark_run_llmobs_error(run_state, exc)
            raise
        finally:
            finalization_events = await self._finalize_run_metrics(context, run_state)

        for event in finalization_events:
            yield event

    async def _finalize_run_metrics(self, context: ExecutionContext, run_state: _RunState) -> list[Event]:
        # The metrics row cannot be written here: the terminal outcome
        # (cancelled, failed, the error that ended the run) is only known
        # to ``Executable.run``, one frame out. Writing here anyway is what
        # produced two rows per failed call — this one, plus run()'s own
        # insert carrying the error. So publish a finalizer instead and let
        # run() invoke it exactly once from its ``finally``.
        #
        # run() fires it in the background: awaiting the DB round-trip
        # would gate the async generator's completion (and thus the SSE
        # connection close / worker release) on work the user is no longer
        # waiting on. The module-level drain in the shutdown lifespan awaits
        # that task so a rolling deploy doesn't lose the row.
        #
        # The LLMObs span close stays synchronous — it's a local in-process
        # annotation/close with no I/O and must run on every exit (success,
        # exception, generator close) so the trace tree is consistent.
        if TYPE_CHECKING:
            assert isinstance(self, Agent)

        finalization_events: list[Event] = []
        finalization_metrics_phase = TracePhase.start(
            context,
            "finalize_turn_metrics",
            "Finalize turn metrics",
        )
        try:
            # Cleanup must never yield while the consumer is closing us.
            # Emit these local diagnostics only after normal finalization.
            finalization_events.append(finalization_metrics_phase.start_event())
            try:
                final_duration_seconds = time.perf_counter() - run_state.execution_start
                context.add_custom_metric(
                    "turn_budget",
                    {
                        **run_state.turn_budget.to_audit_dict(turn=run_state.turn_state.turn),
                        "empty_response_retries": run_state.turn_state.empty_response_retries,
                    },
                )
                context.finalize_execution_metrics = functools.partial(
                    self._log_final_metrics,
                    context=context,
                    run_state=run_state,
                    duration_seconds=final_duration_seconds,
                )
            except (Exception, asyncio.CancelledError) as exc:
                if not isinstance(exc, (OperationCancelled, asyncio.CancelledError)):
                    _mark_run_llmobs_error(run_state, exc)
                finalization_events.append(
                    await _complete_trace_phase(context, finalization_metrics_phase, success=False, exc=exc)
                )
                raise
            finalization_events.append(await _complete_trace_phase(context, finalization_metrics_phase))
            close_llmobs_phase = TracePhase.start(
                context,
                "close_llmobs_span",
                "Close observability span",
            )
            finalization_events.append(close_llmobs_phase.start_event())
        finally:
            self._close_llmobs_span(context=context, run_state=run_state)
        finalization_events.append(await _complete_trace_phase(context, close_llmobs_phase, result={"closed": True}))
        return finalization_events

    async def _resolve_and_enforce_prompt_guardrails(
        self,
        *,
        content: str,
        context: ExecutionContext,
        execution_plan: GuardrailExecutionPlan | None,
        prompt_background_job_scheduled: bool,
        run_id: str | None,
        prior_history: list[dict[str, Any]],
    ) -> GuardrailExecutionPlan:
        """Enforce blocking prompt guardrails and schedule background ones; return this turn's plan.

        A caller that already resolved the turn (persisted chat) passes its plan; otherwise the agent's plan is
        narrowed to this input here, the same way.
        """
        if TYPE_CHECKING:
            assert isinstance(self, Agent)

        if execution_plan is None:
            turn = await resolve_prompt_guardrail_turn(
                await resolve_guardrail_execution_plan(self._db_agent_id),
                conversation_id=context.conversation_id,
                message_id=context.message_id,
                prior_history=prior_history,
            )
            plan, dialogue = turn.plan, turn.dialogue
        else:
            plan, dialogue = execution_plan, context.guardrail_dialogue
        prompt_blocking = plan.prompt_blocking
        if prompt_blocking:
            prompt_blocking_started_at = time.perf_counter()
            try:
                evaluation = await evaluate_guardrails(
                    content,
                    prompt_blocking,
                    stage="prompt",
                    tenant=get_tenant_id(),
                    conversation_id=context.conversation_id or context.call_id,
                    root_call_id=context.root_call_id,
                    model_policy=None,
                    conversation_context=dialogue,
                )
            except Exception as failure:
                runtime_events.log_agent_prompt_guardrail_failed(logger, exc_info=failure)
                await _record_blocking_guardrail_evaluation(
                    run_id,
                    prompt_blocking,
                    stage="prompt",
                    started_at=prompt_blocking_started_at,
                    status=GuardrailEvaluationStatus.FAILED_CLOSED,
                    error_type=type(failure).__name__,
                    error_message=redact_text(str(failure), max_chars=512),
                )
                context.add_custom_metric(
                    "prompt_blocking_guardrails",
                    {
                        "status": GuardrailEvaluationStatus.FAILED_CLOSED,
                        "guardrail_ids": [item.slug for item in prompt_blocking],
                    },
                )
                raise _PromptGuardrailError(
                    "PromptGuardrailEvaluationError",
                    "The prompt could not be checked against its assigned guardrails.",
                ) from failure
            blocked = evaluation if not evaluation.passed else None
            await _record_blocking_guardrail_evaluation(
                run_id,
                prompt_blocking,
                stage="prompt",
                started_at=prompt_blocking_started_at,
                evaluation=evaluation,
            )
            context.add_custom_metric(
                "prompt_blocking_guardrails",
                {
                    "status": GuardrailEvaluationStatus.BLOCKED
                    if blocked is not None
                    else GuardrailEvaluationStatus.ALLOWED,
                    "state": evaluation.state,
                    "guardrail_ids": [item.slug for item in prompt_blocking],
                    "triggered_guardrail_ids": list(evaluation.triggered_guardrail_ids),
                },
            )
            if blocked is not None:
                raise _PromptGuardrailError(
                    "PromptGuardrailBlockedError",
                    blocked.replacement_message or "The prompt was blocked by a guardrail.",
                    evaluation=blocked,
                )

        # Persisted chat schedules the cancel/replace job before dispatch. Every other surface has no answer the
        # check could still replace, so it records the background verdict as an audit.
        if not prompt_background_job_scheduled and plan.prompt_background:
            # Background evaluations outlive the turn, so they must not inherit its root-turn authority.
            with detached_root_turn():
                fire_and_forget(
                    self._evaluate_background_guardrails(
                        content=content,
                        guardrails=plan.prompt_background,
                        stage="prompt",
                        context=context,
                        run_id=run_id,
                        conversation_context=dialogue,
                        started_at=time.perf_counter(),
                    ),
                    description=f"prompt-guardrails:{context.call_id}",
                )
        return plan

    async def resolve_turn_model(
        self, model: str | None, *, response_format: ResponseFormat | None
    ) -> ResolvedTenantModel:
        """The model a run of this agent's turns resolves to.

        An available explicit choice wins; an unavailable choice falls through to a capable
        tenant model. The turn loop publishes any resulting change before dispatch.
        """
        if TYPE_CHECKING:
            assert isinstance(self, Agent)

        return await resolve_tenant_model(
            get_tenant_id(),
            model or self.config.llm_config.get("model"),
            task=f"agent '{self.name}'",
            principal=get_auth_principal(),
            allow_fallback=True,
            require_json_object=response_format is not None and response_format["type"] == "json_object",
            require_json_schema=response_format is not None and response_format["type"] == "json_schema",
        )

    async def _prepare_run(
        self,
        *,
        input: str,
        context: ExecutionContext,
        execution_start: float,
        max_turns: int | None,
        model: str | None,
        temperature: float | None,
        max_tokens: int | None,
        top_p: float | None,
        frequency_penalty: float | None,
        presence_penalty: float | None,
        response_format: dict[str, Any] | None,
        verbosity: str | None,
        reasoning_summary: str | None,
        reasoning: ReasoningConfig | None = None,
        include_reasoning: bool | None = None,
        show_reasoning: bool | None = None,
        tool_choice: str | dict[str, Any] | None = None,
        selected_tools: list[str] | None,
        request_context: RuntimeContext,
        history_preloaded: bool,
        user_turn_started_at: datetime | None = None,
        child_notice_input: ConversationPartData | None = None,
        skip_initial_pending_injection_check: bool = False,
        is_blocking_sub_agent: bool = False,
        guardrail_execution_plan: GuardrailExecutionPlan | None = None,
        prompt_background_job_scheduled: bool = False,
        guardrail_run_id: str | None = None,
        guardrail_user_prompt: str | None = None,
    ) -> _RunState:
        """Assemble request context, history, memory, and per-_do() caches
        into a single ``_RunState`` value.

        Enforces blocking prompt guardrails before the current prompt reaches
        memory management or the agent model, then appends the user message,
        manages memory, and opens the LLMObs span.
        No events are emitted here.
        """

        if TYPE_CHECKING:
            assert isinstance(self, Agent)

        return await _RunPreparation(
            agent=self,
            input=input,
            context=context,
            execution_start=execution_start,
            max_turns=max_turns,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            top_p=top_p,
            frequency_penalty=frequency_penalty,
            presence_penalty=presence_penalty,
            response_format=response_format,
            verbosity=verbosity,
            reasoning_summary=reasoning_summary,
            reasoning=reasoning,
            include_reasoning=include_reasoning,
            show_reasoning=show_reasoning,
            tool_choice=tool_choice,
            selected_tools=selected_tools,
            request_context=request_context,
            history_preloaded=history_preloaded,
            user_turn_started_at=user_turn_started_at,
            child_notice_input=child_notice_input,
            skip_initial_pending_injection_check=skip_initial_pending_injection_check,
            is_blocking_sub_agent=is_blocking_sub_agent,
            initial_guardrail_plan=guardrail_execution_plan,
            prompt_background_job_scheduled=prompt_background_job_scheduled,
            guardrail_run_id=guardrail_run_id,
            guardrail_user_prompt=guardrail_user_prompt,
        ).execute()

    async def _log_final_metrics(
        self,
        *,
        context: ExecutionContext,
        run_state: _RunState,
        duration_seconds: float,
        success: bool,
        error_type: str | None,
        error_message: str | None,
    ) -> None:
        """Emit the per-call ExecutionMetrics row. Best-effort — never raises.

        The single writer for this call's row. ``Executable.run`` invokes it
        from its ``finally`` once the terminal outcome is known, so the row
        carries the run's real success and error without a second insert
        racing this one.
        """
        if not context.conversation_id:
            return
        # ``get_llm_metrics`` reads aggregator state that's been mutated
        # across the run; keep it inside the try/except so an unexpected
        # raise (corrupted aggregator, KeyError on missing model entry,
        # etc.) doesn't propagate out of ``_do``'s ``finally`` block and
        # block ``_close_llmobs_span`` from running.
        try:
            await self._drain_context_usage_snapshot_tasks(context, run_state)
            llm = context.get_llm_metrics()
            custom_metrics = dict(context.get_custom_metrics())
            latency_stages_ms = build_latency_stage_summary_ms(custom_metrics)
            if latency_stages_ms:
                custom_metrics["latency_stages_ms"] = latency_stages_ms
            await ExecutionService.log_execution_metrics(
                call_id=context.call_id,
                conversation_id=context.conversation_id,
                execution_type=ExecutionType.AGENT,
                metrics=ExecutionMetrics(
                    duration=duration_seconds,
                    success=success,
                    error_type=error_type,
                    error_message=error_message,
                    total_tokens=llm["total_tokens"],
                    input_tokens=llm["input_tokens"],
                    output_tokens=llm["output_tokens"],
                    total_cost=llm["total_cost"],
                    llm_calls=llm["llm_calls"],
                    models_used=llm["models_used"],
                    context_window_size=llm["context_window_size"],
                    context_usage_percentage=llm["context_usage_percentage"],
                    custom_metrics=custom_metrics,
                ),
            )
        except Exception as e:  # noqa: BLE001 — metrics are best-effort
            _record_context_error(context, "Agent._log_final_metrics", e)
            runtime_events.log_agent_metrics_record_failed(
                logger, redact_text(str(e), max_chars=500), context.call_id, context.conversation_id, exc_info=True
            )

    @staticmethod
    async def _drain_context_usage_snapshot_tasks(context: ExecutionContext, run_state: _RunState) -> None:
        while run_state.context_usage_snapshot_tasks:
            task = run_state.context_usage_snapshot_tasks.pop(0)
            snapshot = await task
            if snapshot is not None:
                attach_context_usage_snapshot(context, snapshot)

    @staticmethod
    def _attach_context_usage_snapshot_task(context: ExecutionContext, task: asyncio.Task[Any]) -> None:
        if task.cancelled():
            return
        try:
            snapshot = task.result()
        except asyncio.CancelledError:
            return
        if snapshot is not None:
            attach_context_usage_snapshot(context, snapshot)

    def _close_llmobs_span(
        self,
        *,
        context: ExecutionContext,
        run_state: _RunState,
    ) -> None:
        """Annotate + close the agent-level LLMObs span. Best-effort — never raises."""
        if TYPE_CHECKING:
            assert isinstance(self, Agent)

        if run_state.llmobs_handle is None:
            return
        try:
            llm = context.get_llm_metrics()
            annotate_llmobs_span(
                span=run_state.llmobs_handle.span,
                output_data=f"completed={run_state.turn_state.completed}, turns={run_state.turn_state.turn}",
                metrics={
                    "turns": float(run_state.turn_state.turn),
                    "duration_seconds": time.perf_counter() - run_state.execution_start,
                    "input_tokens": float(llm.get("input_tokens", 0)),
                    "output_tokens": float(llm.get("output_tokens", 0)),
                    "total_cost": float(llm.get("total_cost", 0.0)),
                },
                tags={
                    "agent.name": self.name,
                    "agent.completed": str(run_state.turn_state.completed),
                    "agent.turns": str(run_state.turn_state.turn),
                },
            )
        except Exception as e:  # noqa: BLE001 — observability must never break _do's finally
            runtime_events.log_agent_llm_observation_completion_failed(
                logger, self.name, redact_text(str(e)), exc_info=True
            )
        run_state.llmobs_handle.close()


def _record_turn_error(event: Event, context: ExecutionContext, run_state: _RunState) -> None:
    event_execution_status = None
    if event.call_id == context.call_id:
        _, event_execution_status = terminal_outcome_from_metadata(getattr(event.metadata, "additional_data", None))
    if event.call_id == context.call_id and (
        event_execution_status == "failed" or (event.type == EventType.ERROR and event_execution_status != "cancelled")
    ):
        event_content = event.content if isinstance(event.content, dict) else {}
        event_error_type = str(event_content.get("error_type") or "ExecutionError")
        event_error_message = str(
            event_content.get("error_message") or event_content.get("message") or event.content or "Execution failed"
        )
        if event_execution_status == "failed" or event_error_type not in {
            "OperationCancelled",
            "CancelledError",
        }:
            mark_llmobs_span_error(
                span=run_state.llmobs_handle.span if run_state.llmobs_handle is not None else None,
                error_type=event_error_type,
                error_message=event_error_message,
            )


@dataclasses.dataclass(eq=False, repr=False)
class _RunPreparation:
    """Assemble the request, history, model and tools before starting the run."""

    agent: "Agent"
    input: str
    context: ExecutionContext
    execution_start: float
    max_turns: int | None
    model: str | None
    temperature: float | None
    max_tokens: int | None
    top_p: float | None
    frequency_penalty: float | None
    presence_penalty: float | None
    response_format: dict[str, Any] | None
    verbosity: str | None
    reasoning_summary: str | None
    reasoning: ReasoningConfig | None
    include_reasoning: bool | None
    show_reasoning: bool | None
    tool_choice: str | dict[str, Any] | None
    selected_tools: list[str] | None
    request_context: RuntimeContext
    history_preloaded: bool
    user_turn_started_at: datetime | None
    child_notice_input: ConversationPartData | None
    skip_initial_pending_injection_check: bool
    is_blocking_sub_agent: bool
    initial_guardrail_plan: GuardrailExecutionPlan | None
    prompt_background_job_scheduled: bool
    guardrail_run_id: str | None
    guardrail_user_prompt: str | None

    async def execute(self) -> _RunState:
        await self._prepare_context()
        await self._resolve_model_and_budget()
        await self._restore_history()
        await self._prepare_prompt()
        self._configure_tools()

        llmobs_handle = start_llmobs_span(
            "agent",
            name=f"agent.conversation:{self.agent.name}",
            ml_app=resolve_ml_app(self.agent.name),
            session_id=self.context.conversation_id or self.context.root_call_id or self.context.call_id,
            input_data=self.input,
            tags={
                "agent.name": self.agent.name,
                "agent.max_turns": str(self.resolved_max_turns),
                "conversation_id": self.context.conversation_id or "",
            },
        )

        # Close the span on any exception between here and the return —
        # ``_do``'s ``try/finally`` only runs after this method returns
        # ``run_state``, so an exception in ``_RunState(...)`` (or
        # anything else slipped between span-open and return) would
        # otherwise leak the span.
        try:
            run_state = _RunState(
                request_context=self.request_context,
                executor=self.executor,
                params=self.params,
                system_messages=self.cached_system_messages,
                tools=self.cached_tools,
                injection_invariants=self.injection_invariants,
                max_turns=self.resolved_max_turns,
                resolved_tenant_model=self.resolved_tenant_model,
                guardrail_execution_plan=self.guardrail_execution_plan,
                guardrail_run_id=self.guardrail_run_id,
                turn_state=TurnState(),
                llmobs_handle=llmobs_handle,
                execution_start=self.execution_start,
                allowed_artifact_types=self.allowed_artifact_types,
                trace_events=sorted(
                    self.trace_recorder.events,
                    key=lambda event: event.seq if type(event.seq) is int else sys.maxsize,
                ),
                # A resumed invocation's first turn reads the input it resumed for.
                skip_initial_pending_injection_check=bool(self.skip_initial_pending_injection_check)
                and not self.resumed_parts,
                is_blocking_sub_agent=bool(self.is_blocking_sub_agent),
                resumed_final_answer=self.resumed_final_answer,
                initial_input_part_ids=frozenset(
                    part.id
                    for part in self.resumed_parts
                    if part.part_type == "user"
                    and part.content
                    and (
                        part.extra_metadata.get("injected")
                        or part.extra_metadata.get("message_kind") == "parent_agent_message"
                    )
                )
                | ({self.context.message_id} if self.context.message_id is not None else set()),
                # ``initial_seq`` is one past the persisted root user-message
                # part that started this run. Artifact-action parts with a
                # greater seq are external input that landed mid-turn.
                root_user_message_seq=(
                    self.recovered_user_seq
                    if resumed_foreground_turn_budget(self.context) is not None
                    else self.context.initial_seq - 1
                    if self.context.parent_call_id is None and self.context.initial_seq is not None
                    else None
                ),
            )
            if self.resumed_turn_budget is not None:
                run_state.restore_turn_budget_checkpoint(self.resumed_turn_budget)
            return run_state
        except Exception as exc:
            mark_llmobs_span_error(
                span=llmobs_handle.span,
                error_type=type(exc).__name__,
                error_message=str(exc),
            )
            llmobs_handle.close()
            raise

    async def _prepare_context(self) -> None:
        require_selected_foreground_approval_tools(
            self.agent.tool_manager,
            self.selected_tools,
            self.request_context,
            call_id=self.context.call_id,
        )
        self.context.saved_agent_definition = (
            SavedAgentDefinition(agent_id=self.agent._db_agent_id, revision=self.agent.config.revision)
            if self.agent._db_agent_id is not None
            else None
        )
        self.trace_recorder = TracePhaseRecorder(self.context)
        # Resolve run-owned policy without rewriting a caller's reusable context.
        retrieval_mode = resolve_retrieval_mode(self.agent.config.retrieval_mode, self.request_context.retrieval_mode)
        self.request_context = dataclasses.replace(
            self.request_context,
            memory_policy=effective_memory_policy(
                self.agent.config.memory_policy,
                self.request_context.memory_policy,
                get_auth_principal(),
                memory_enabled=self.request_context.memory_enabled,
                chat_search_enabled=self.request_context.chat_search_enabled,
            ),
            archival_recall_items=self.request_context.archival_recall_items
            if self.request_context.memory_enabled
            else [],
            retrieval_mode=retrieval_mode,
        )

        self.recovered_user_seq = (
            self.request_context.recovered_user_message_seq
            if self.context.parent_call_id is None or resumed_foreground_turn_budget(self.context) is not None
            else None
        )

        if self.request_context.agent_invocation_mode is AgentInvocationMode.DELEGATED:
            await delegated_retrieval.prepare_delegated_knowledge(
                self.agent._db_agent_id,
                self.agent.config.kb_retrieval_options,
                self.input,
                self.request_context,
                model=self.model or self.agent.config.llm_config.get("model"),
            )

        request_context_result: dict[str, Any] = {}
        with self.trace_recorder.capture(
            "prepare_request_context",
            "Prepare request context",
            result=request_context_result,
        ):
            # Resolve the catalog once. ``prepare_request_context`` returns a
            # copy of this runtime context and only rewrites prompt-block state;
            # the two fields the runtime tool filter reads --
            # ``eval_environment`` and ``goal_mode_active`` -- round-trip through
            # ``RuntimeContext.copy()`` unchanged, so re-resolving afterwards
            # reproduced this exact list over the full catalog every turn.
            turn_tools = await self.agent.resolve_turn_tools(
                self.selected_tools,
                request_context=self.request_context,
                response_format=self.response_format,
                retrieval_mode=retrieval_mode,
            )
            self.cached_tools, self.allowed_tool_names = turn_tools.definitions, turn_tools.names
            self.allowed_artifact_types = turn_tools.artifact_types
            request_context_result["artifact_type_count"] = len(self.allowed_artifact_types)
            self.request_context = await self.agent.prepare_request_context(self.request_context, self.context)
            self.context.budget_context = self.request_context.budget_context
            request_context_result["context_blocks_injected"] = self.request_context.context_blocks_injected
        _record_request_context_custom_metrics(self.context, self.request_context)

        # Root-only DB rebuild; ToolExecutor supplies sub-agent scoped history.
        # Each rebuilt message carries its source part seq under ``_seq``.
        if (
            not self.history_preloaded
            and not self.context.conversation_history
            and self.context.conversation_id
            and not self.context.parent_call_id
        ):
            try:
                history_result: dict[str, Any] = {}
                with self.trace_recorder.capture(
                    "load_conversation_history",
                    "Load conversation history",
                    result=history_result,
                ):
                    self.context.conversation_history = await self.agent._rebuild_llm_history_from_parts(
                        self.context.conversation_id,
                        parent_call_id=None,
                    )
                    history_result["message_count"] = len(self.context.conversation_history)
            except (ConnectionError, RuntimeError, OSError) as e:
                runtime_events.log_agent_history_rebuild_failed(
                    logger, self.context.conversation_id, redact_text(str(e))
                )
                raise RuntimeError(
                    f"Failed to rebuild LLM history for conversation '{self.context.conversation_id}'"
                ) from e

        prior_history = self.context.conversation_history
        if self.recovered_user_seq is not None:
            prior_history = [
                message
                for message in prior_history
                if isinstance(sequence := message.get(SEQ_KEY), int) and sequence < self.recovered_user_seq
            ]
        self.context.guardrail_dialogue = guardrail_conversation_context(prior_history)
        prompt_guardrail_result: dict[str, Any] = {}
        with self.trace_recorder.capture(
            "enforce_prompt_guardrails",
            "Enforce prompt guardrails",
            result=prompt_guardrail_result,
        ):
            self.guardrail_execution_plan = await self.agent._resolve_and_enforce_prompt_guardrails(
                content=self.input,
                context=self.context,
                execution_plan=self.initial_guardrail_plan,
                prompt_background_job_scheduled=self.prompt_background_job_scheduled,
                run_id=self.guardrail_run_id,
                prior_history=prior_history,
            )
            prompt_guardrail_result["blocking_count"] = len(self.guardrail_execution_plan.prompt_blocking)
            prompt_guardrail_result["background_count"] = len(self.guardrail_execution_plan.prompt_background)
        guardrail_request = self.guardrail_user_prompt if self.guardrail_user_prompt is not None else self.input
        self.context.guardrail_dialogue = guardrail_conversation_context(
            (*self.context.guardrail_dialogue, {"role": "user", "content": guardrail_request})
        )

    async def _resolve_model_and_budget(self) -> None:
        self.normalized_model = (
            normalize_supported_model_id(self.model, field_name="model override") if self.model is not None else None
        )
        current_model: str | None = self.normalized_model or self.agent.config.llm_config.get("model")
        configured_response_format = self.agent.config.llm_config.get("response_format")
        effective_response_format = (
            self.response_format if self.response_format is not None else configured_response_format
        )
        self.validated_response_format = (
            validate_response_format(effective_response_format) if effective_response_format is not None else None
        )
        requires_json_schema = (
            self.validated_response_format is not None and self.validated_response_format["type"] == "json_schema"
        )
        requires_json_object = (
            self.validated_response_format is not None and self.validated_response_format["type"] == "json_object"
        )
        # An explicit ``max_turns=0`` from the caller must reach ``_RunState``
        # unchanged — ``or _owner.config.max_turns`` would silently swap it for
        # the config default.
        self.resolved_max_turns = self.max_turns if self.max_turns is not None else self.agent.config.max_turns
        if isinstance(self.resolved_max_turns, bool) or not isinstance(self.resolved_max_turns, int):
            raise ValueError("max_turns must be an integer")
        if self.resolved_max_turns < 0:
            raise ValueError("max_turns must be greater than or equal to 0")
        self.delegation_resume = self.agent._delegation_resume_state(self.context)
        self.resumed_turn_budget = (
            self.delegation_resume.turn_budget_checkpoint
            if self.delegation_resume is not None
            else resumed_foreground_turn_budget(self.context)
        )
        if self.resumed_turn_budget is not None:
            admitted_budget, _state = parse_turn_budget_checkpoint(self.resumed_turn_budget)
            self.resolved_max_turns = admitted_budget.base_max_turns

        self.resolved_tenant_model = None
        if self.resolved_max_turns > 0 or current_model is None:
            model_policy_result: dict[str, Any] = {}
            with self.trace_recorder.capture(
                "resolve_model_policy",
                "Resolve model policy",
                result=model_policy_result,
            ):
                self.resolved_tenant_model = await self.agent.resolve_turn_model(
                    self.normalized_model, response_format=self.validated_response_format
                )
                if not supports_vision(self.resolved_tenant_model.model) and count_attachment_images(
                    [*(self.context.conversation_history or []), {"role": "user", "content": self.input}]
                ):
                    # Images stay in history until compaction: every run over them, headless ones included, uses
                    # the same deterministic vision model as chat preparation, so the cached prefix holds.
                    self.resolved_tenant_model = await resolve_tenant_model(
                        get_tenant_id(),
                        await resolve_vision_model(get_tenant_id(), self.resolved_tenant_model.model),
                        task=f"agent '{self.agent.name}' with images in history",
                        principal=get_auth_principal(),
                        allow_fallback=False,
                        require_json_object=requires_json_object,
                        require_json_schema=requires_json_schema,
                    )
                model_policy_result["requested_model"] = current_model
                model_policy_result["effective_model"] = self.resolved_tenant_model.model
                model_policy_result["model_remapped"] = self.resolved_tenant_model.model != current_model
                current_model = self.resolved_tenant_model.model
        assert current_model is not None, "an agent run without an explicit model always resolves one"
        self.current_model = current_model
        # Pin the resolved model on context so downstream consumers (notably
        # the tool-executor's compaction call) can size the per-call token
        # ceiling without re-resolving overrides.
        self.context.active_model = self.current_model

    async def _restore_history(self) -> None:
        self.scoped_state_key = self.agent._scoped_agent_state_key(self.context)
        self.resumed_parts = await self.agent._reclaimed_scope_parts(self.context)

        # The pre-request guard fits attachments against the complete outbound payload.
        # The fresh turn has no persisted seq yet and must always be appended.
        user_message: dict[str, Any] = {"role": MessageRole.USER, "content": self.input}
        if self.child_notice_input is not None:
            if (
                not isinstance(self.child_notice_input, ConversationPartData)
                or self.child_notice_input.id != self.context.message_id
                or self.child_notice_input.conversation_id != self.context.conversation_id
                or self.child_notice_input.content != self.input
                or not is_root_receipt(
                    part_type=self.child_notice_input.part_type,
                    parent_call_id=self.child_notice_input.parent_call_id,
                    extra_metadata=self.child_notice_input.extra_metadata,
                )
            ):
                raise ValueError("Child notice input must identify this run's canonical receipt")
            attach_child_notice_result(user_message, self.child_notice_input)
        # Time reaches the model only through ``<sent_at/>`` anchors, so this
        # message is always stamped -- there is no trailing datetime block left
        # to cover a run whose trigger was never persisted. The conversation
        # clock is read here, once for the whole run, and is used only when no
        # persisted part timestamp applies.
        user_message[USER_TURN_STARTED_AT_KEY] = resolve_user_turn_started_at(
            self.user_turn_started_at,
            eval_environment_now(self.request_context.eval_environment),
        )
        if self.recovered_user_seq is not None:
            # A failed-turn retry answers its persisted message where it stands,
            # ahead of the failed attempt's retained tool results.
            positions = [
                index
                for index, message in enumerate(self.context.conversation_history)
                if message.get("role") == MessageRole.USER and message.get(SEQ_KEY) == self.recovered_user_seq
            ]
            if len(positions) != 1:
                raise ValueError("A retried turn requires exactly one accepted user message in canonical history")
            if resumed_foreground_turn_budget(self.context) is None:
                self.context.conversation_history[positions[0]] = {**user_message, SEQ_KEY: self.recovered_user_seq}
            # An approval continuation retains the canonical enriched user row
            # (including multimodal parts), rather than replacing it with raw text.
        elif not any(
            part.part_type == "user" and not part.extra_metadata.get("injected") for part in self.resumed_parts
        ):
            self.context.conversation_history.append(user_message)
        resumed_history = build_sub_agent_scoped_history(
            self.resumed_parts,
            turn_boundary_part_ids=(
                frozenset({self.delegation_resume.wait_request_part_id})
                if self.delegation_resume is not None and self.delegation_resume.wait_request_part_id is not None
                else frozenset()
            ),
        )
        self.context.conversation_history.extend(resumed_history)
        self.resumed_final_answer = (
            resumed_history[-1]["content"]
            if resumed_history
            and resumed_history[-1].get("role") == "assistant"
            and not resumed_history[-1].get("tool_calls")
            and isinstance(resumed_history[-1].get("content"), str)
            else None
        )

        is_sub_agent_call = bool(self.context.parent_call_id)
        checkpoint_scope_key = self.scoped_state_key if is_sub_agent_call else None

        # A scope whose history persists across runs replays its tool-result
        # evictions and may run the next batch here, before the turn-start tail
        # fit. A delegated run without a scope key keeps no history to replay.
        eviction = None
        if self.context.conversation_id is not None and (not is_sub_agent_call or checkpoint_scope_key is not None):
            eviction = await evict_tool_results_at_turn_start(
                self.context.conversation_history,
                conversation_id=self.context.conversation_id,
                scope_key=checkpoint_scope_key,
                model=self.current_model,
                memory_manager=self.agent.memory_manager,
            )
            if eviction is not None:
                self.context.note_history_rewrite("eviction", eviction.removed_tokens)
        if not is_sub_agent_call:
            record_input_receipts(self.context.conversation_id, self.context.conversation_history)

    async def _prepare_prompt(self) -> None:
        prompt_result: dict[str, Any] = {}
        with self.trace_recorder.capture("build_prompt_and_tools", "Build prompt and tools", result=prompt_result):
            # The conversation's stored system messages for this agent scope; its
            # first request renders and stores them. Every model call of the run
            # sends these exact bytes.
            system_messages_result: dict[str, Any] = {}
            with self.trace_recorder.capture(
                "build_system_messages",
                "Build system messages",
                result=system_messages_result,
            ):
                self.cached_system_messages = await self.agent._conversation_system_messages(
                    self.context, self.request_context
                )
                system_messages_result["system_message_count"] = len(self.cached_system_messages)

            # Runtime context derives from request_context plus one datetime
            # snapshot. Both are fixed for the whole run and resolved once here;
            # each turn only re-derives the latest-user injection target.
            # See _inject_runtime_context_into_messages.
            invariant_result: dict[str, Any] = {}
            with self.trace_recorder.capture(
                "resolve_runtime_context_invariants",
                "Resolve runtime context invariants",
                result=invariant_result,
            ):
                self.injection_invariants = self.agent._resolve_runtime_context_invariants(self.request_context)
                invariant_result["context_block_count"] = len(self.injection_invariants.persisted_context_blocks)
                invariant_result["reminder_count"] = len(self.injection_invariants.reminders)
                invariant_result["prefix_count"] = len(self.injection_invariants.prefixes)

            prompt_result["system_message_count"] = len(self.cached_system_messages)
            prompt_result["tool_count"] = len(self.cached_tools)

    def _configure_tools(self) -> None:
        # One ToolExecutor per _do(); sub-agents resolve via tool_manager by role.
        self.executor = ToolExecutor(
            tool_manager=self.agent.tool_manager,
            memory_manager=self.agent.memory_manager,
            agent_name=self.agent.name,
            agent_id=self.agent._tool_assignment_agent_id or self.agent._db_agent_id,
            sub_agent_parent_id=self.agent._db_agent_id,
            expected_tool_fingerprints=(
                self.agent._tool_assignment_policy_fingerprints
                if self.agent._tool_assignment_policy_fingerprints is not None
                else self.agent._active_tool_policy_fingerprints
            ),
            expected_sub_agent_fingerprints=self.agent._active_sub_agent_fingerprints,
            agent_state_scope_key=self.scoped_state_key,
            allowed_tool_names=self.allowed_tool_names,
            inherited_tool_names=frozenset(self.allowed_tool_names) if self.selected_tools is not None else None,
            own_assignment_agent_id=self.agent._db_agent_id if self.agent._own_assignment_tool_names else None,
            own_assignment_tool_names=self.agent._own_assignment_tool_names,
            own_tool_fingerprints=self.agent._active_tool_policy_fingerprints,
            runtime_tool_fingerprints={
                name: fingerprint
                for name, fingerprint in self.agent._run_tool_fingerprints.items()
                if name in self.allowed_tool_names
            },
        )

        self.params = LLMCallOverrides(
            model=self.normalized_model,
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            top_p=self.top_p,
            frequency_penalty=self.frequency_penalty,
            presence_penalty=self.presence_penalty,
            verbosity=self.verbosity if self.verbosity is not None else self.agent.config.verbosity,
            reasoning=self.reasoning,
            include_reasoning=self.include_reasoning,
            reasoning_summary=self.reasoning_summary,
            show_reasoning=self.show_reasoning,
            tool_choice=self.tool_choice,
            response_format=dict(self.validated_response_format)
            if self.validated_response_format is not None
            else None,
        )
