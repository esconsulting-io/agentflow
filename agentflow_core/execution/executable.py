"""Run tools, agents and sub-agents and record their lifecycle events."""

from abc import ABC, abstractmethod
import asyncio
from collections.abc import AsyncGenerator
import contextlib
from dataclasses import replace
from datetime import datetime, timezone
import time
from typing import TYPE_CHECKING, Any, Literal, cast
import uuid

from agentflow_core import outbox_service
from agentflow_core.agent_chat_error_classifier import (
    STRUCTURED_ERROR_INFO_KEYS,
    classify_agent_chat_error,
    error_part_content,
    error_part_extra_metadata,
)
from agentflow_core.cancellation import OperationCancelled, deregister_call
from agentflow_core.config.settings import DEFAULT_EXECUTABLE_TIMEOUT
from agentflow_core.context.call_registration import register_call
from agentflow_core.context.tool_context import get_tenant_id, get_user_id
from agentflow_core.context_usage import DEBUG_CAPTURE_METRIC_KEY
from agentflow_core.database.errors import DatabaseBusyError
from agentflow_core.exceptions import FrameworkError
from agentflow_core.execution import recording as execution_service, trace_phases
from agentflow_core.execution.approval_dispatch import ApprovalDispatchParked
from agentflow_core.execution.background_errors import BackgroundTurnDeferred
from agentflow_core.execution.delegation_events import DelegationParked
from agentflow_core.execution.executable_run_steps import (
    FailureReport,
    RunOptions,
    RunState,
    RunTrace,
    exception_error_fields,
    pop_run_options,
    record_execution_metrics,
)
from agentflow_core.execution.interrupted_join import preserve_interrupted_foreground_join
from agentflow_core.execution_contract import (
    HANDLER_RECORD_AGENT_TEXT_SEGMENT,
    ExecutionType,
    RootTurnAuthorityLost,
    build_terminal_agent_text_part_id,
    execution_status_for_terminal_outcome,
)
from agentflow_core.live_content import get_live_stream_content_type, is_live_stream_content_type
from agentflow_core.models.events import (
    RESULT_SEGMENT_BOUNDARY_KEY,
    RESULT_SEGMENT_DISCARD_KEY,
    USER_INTERACTION_EVENT_TYPES,
    Event,
    EventMetadata,
    EventType,
)
from agentflow_core.models.executable import (
    ExecutionContext,
    ExecutionMetrics,
    _has_durable_assistant_message_state,
    ensure_owned_seq_capacity,
    is_reasoning_content_type,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text, redact_value
from agentflow_core.utils.async_tasks import fire_and_forget
from agentflow_core.utils.display_name import resolve_tool_display_name
from agentflow_core.utils.icon_resolver import get_icon_metadata
from agentflow_core.utils.serialization import safe_json_loads

if TYPE_CHECKING:
    from agentflow_core.execution.trace_phases import TracePhase

logger = get_logger()


class Executable(ABC):
    """
    Base class for executable components (agents, tools, sub-agents).
    Provides execution lifecycle, event streaming, and performance metrics.
    """

    def __init__(
        self,
        name: str | None = None,
        description: str | None = None,
        label: str | None = None,
        icon: str | None = None,
        verbose: bool = False,
        timeout: float | None = None,
        enable_metrics: bool = True,
    ):
        """Initialize an Executable with core functionality."""
        self.name = name or getattr(self, "name", self.__class__.__name__)
        self.description = description or getattr(self, "description", f"Executable: {self.name}")
        self.label = label or getattr(self, "label", None)
        self.icon = icon or getattr(self.__class__, "_default_icon", None)
        self.verbose = verbose
        self.timeout = DEFAULT_EXECUTABLE_TIMEOUT if timeout is None else timeout
        self.enable_metrics = enable_metrics

        self.request_count = 0
        self.total_duration = 0.0
        self.success_count = 0
        self.error_count = 0

    @property
    def role(self) -> ExecutionType:
        """
        Execution type for this executable (AGENT, SUB_AGENT, TOOL, SUB_TOOL).
        """
        class_role = getattr(self.__class__, "_role", None)
        if class_role is not None:
            return class_role
        raise NotImplementedError(f"{self.__class__.__name__} must define a 'role' property or '_role' class attribute")

    def _resolve_display_name(self, label: str | None) -> str:
        if self.role in (ExecutionType.TOOL, ExecutionType.SUB_TOOL):
            return resolve_tool_display_name(name=self.name, decorator_label=label)
        return label or self.name

    def get_display_metadata(self) -> dict[str, Any]:
        """Return display metadata for timeline/event rendering.

        Cache the computed values once, but return a fresh shallow copy so callers
        cannot mutate shared state across concurrent tool executions.
        """
        if not hasattr(self, "_display_metadata_cache"):
            self._display_metadata_cache = {
                "icon": self.icon,
                "icon_color": getattr(self, "icon_color", None),
                "animation_type": getattr(self, "animation_type", None),
                "content_type": getattr(self, "inferred_content_type", None),
                # Tool labels have no tenant override. Agent labels remain
                # unresolved here so the response boundary can apply overrides.
                "display_name": self._resolve_display_name(self.label),
                "description": self.description,
                "source_type": getattr(self, "source_type", None),
                "show_prompt_to_user": getattr(self, "show_prompt_to_user", False),
                "show_in_timeline": getattr(self, "show_in_timeline", True),
                "show_in_panel": getattr(self, "show_in_panel", False),
            }
        return dict(self._display_metadata_cache)

    def get_display_metadata_for_call(
        self,
        *,
        tool_args: dict[str, Any],
        display_metadata: dict[str, Any] | None,
    ) -> dict[str, Any] | None:
        """Return call-specific display metadata for timeline/event rendering."""
        _ = tool_args
        return display_metadata

    def _execution_role(self, context: ExecutionContext) -> ExecutionType:
        """Catalog role describes eligibility for delegation. A direct call leads its own chat."""
        if self.role in (ExecutionType.AGENT, ExecutionType.SUB_AGENT):
            return context.execution_role
        return self.role

    def _metadata_with_contract_fields(
        self, context: ExecutionContext, metadata: EventMetadata | None
    ) -> EventMetadata:
        """Attach stable executable identity fields to public event metadata."""
        base = metadata or EventMetadata()
        role_value = self._execution_role(context).value
        additional_data = dict(base.additional_data or {})
        additional_data.update(
            {
                "role": role_value,
                "call_type": role_value,
                "executable_type": role_value,
                "executable_name": self.name,
            }
        )
        if self.role in (ExecutionType.TOOL, ExecutionType.SUB_TOOL):
            return replace(
                base,
                additional_data=additional_data,
                display_name=self._resolve_display_name(base.display_name or self.label),
            )
        return replace(base, additional_data=additional_data)

    async def run(
        self,
        input: str,
        *,
        stream: bool = True,
        verbose: bool | None = None,
        call_id: str | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        metadata: EventMetadata | None = None,
        conversation_id: str | None = None,
        message_id: str | None = None,
        conversation_history: list[dict[str, Any]] | None = None,
        initial_seq: int | None = None,
        seq_block_end: int | None = None,
        cancellation_token: asyncio.Event | None = None,
        **kwargs,
    ) -> AsyncGenerator[Event, None]:
        """
        Execute with lifecycle management and streaming.

        Args:
            input: Input to process.
            stream: Controls response delivery mode.
                - True: DELTA events are yielded immediately as they occur (streaming).
                - False: DELTA events are aggregated; final result sent in END event only.
            verbose: Controls visibility of nested execution events (tools, sub-agents).
                - True: All nested START/DELTA/END events are emitted to the client.
                - False: Nested events are suppressed; only this execution's events are emitted.
                Note: Approval events always emit regardless of this setting.
            call_id: Unique identifier for this execution.
            parent_call_id: Parent execution ID for nesting.
            root_call_id: Root execution ID for the entire call chain.
            metadata: Additional metadata.
            conversation_id: Conversation context ID.
            message_id: Message context ID.
            conversation_history: Conversation history for context.
            initial_seq: Starting sequence number (for continuing existing conversations).
            seq_block_end: Exclusive end of the reserved seq block ``initial_seq`` starts in.
            cancellation_token: External cancellation token from parent execution.
                If provided, this execution shares the parent's cancellation signal
                and will not register/deregister its own call in the cancellation registry.

        Yields:
            Event: Stream of execution events (START, DELTA*, END or ERROR).
        """
        if call_id is None:
            call_id = str(uuid.uuid4())
        options = pop_run_options(kwargs)
        # If external cancellation token provided, use it; otherwise register our own
        owns_registration = cancellation_token is None
        if cancellation_token is None:
            cancellation_token = await register_call(call_id)
        context = self._build_run_context(
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            stream=stream,
            verbose=self.verbose if verbose is None else verbose,
            metadata=metadata,
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history,
            cancellation_token=cancellation_token,
            options=options,
            initial_seq=initial_seq,
            seq_block_end=seq_block_end,
            kwargs=kwargs,
        )
        state = RunState(owns_registration=owns_registration)
        execution_start_event = await self._open_run_lifecycle(input, context, state, options)
        try:
            # Emit START for the root execution regardless of verbose so clients can
            # reliably bind stream lifecycle to a call_id. Nested START events remain
            # gated by verbose to avoid exposing tool/sub-agent containers when verbose=False.
            if execution_start_event is not None:
                yield execution_start_event
        except BaseException as exc:
            self._fail_execution_setup_phase(state, context, exc)
            if owns_registration:
                await deregister_call(call_id)
            raise
        run_trace = RunTrace(start_time=time.perf_counter())
        try:
            request_context = kwargs.get("request_context")
            run_trace.start(
                context,
                input=input,
                executable_name=self.name,
                role=self._execution_role(context),
                request_context=request_context,
            )
            if state.setup_phase is not None:
                yield state.setup_phase.start_event()
        except BaseException as exc:
            await self._abort_run_setup(state, context, run_trace, exc)
            raise
        try:
            # ``aclosing`` closes the body stream, and through it ``_do``, on every exit path, so ``_do``'s
            # ``finally`` blocks (tool-result persistence, history writes) run now rather than at GC.
            async with contextlib.aclosing(self._stream_body_events(input, context, state, kwargs)) as body_events:
                async for body_event in body_events:
                    yield body_event
            if state.error_event_seen:
                return
            self._settle_run_result(context, state)
        except OperationCancelled as cancelled:
            cancel_outcome = cancelled.terminal_outcome
            setup_end_event = self._stop_run(
                state, context, "cancelled", "OperationCancelled", "Operation cancelled by user request"
            )
            if setup_end_event is not None:
                yield setup_end_event
            yield await self._cancelled_end_event(context, run_trace, cancel_outcome)
            return
        except (DelegationParked, ApprovalDispatchParked, BackgroundTurnDeferred):
            state.success = False
            state.execution_status = "waiting"
            # Usage is already recorded per actual provider call. This attempt
            # has no terminal execution metric or END event until it resumes.
            raise
        except asyncio.CancelledError:
            # Preserve cooperative cancellation semantics end-to-end.
            if await self._preserve_interrupted_join(context, state):
                raise
            setup_end_event = self._stop_run(
                state, context, "cancelled", "CancelledError", "Execution task was cancelled"
            )
            if setup_end_event is not None:
                yield setup_end_event
            raise
        except GeneratorExit:
            self._stop_run(
                state, context, "cancelled", "GeneratorExit", "Execution stream was closed before completion"
            )
            raise
        except Exception as e:  # noqa: BLE001 — top-level execution catch-all; CancelledError handled above
            logger.warning(
                "Execution failed",
                event="execution.failed",
                data={
                    "root_call_id": context.root_call_id or context.call_id,
                    "error_type": type(e).__name__,
                    **({"admission_scope": e.scope} if isinstance(e, DatabaseBusyError) else {}),
                },
                exc_info=True,
            )
            setup_end_event = self._fail_run(state, context, e)
            if setup_end_event is not None:
                yield setup_end_event
            yield await self._failure_error_event(context, run_trace, state, e)
            return
        finally:
            await self._finalize_run(context, state, run_trace, conversation_history)

        if state.success or state.terminal_outcome is not None:
            async with contextlib.aclosing(self._finalize_phase_events(context, state)) as phase_events:
                async for phase_event in phase_events:
                    yield phase_event
            yield await self._terminal_end_event(context, state)

    def _build_run_context(
        self,
        *,
        call_id: str,
        parent_call_id: str | None,
        root_call_id: str | None,
        stream: bool,
        verbose: bool,
        metadata: EventMetadata | None,
        conversation_id: str | None,
        message_id: str | None,
        conversation_history: list[dict[str, Any]] | None,
        cancellation_token: asyncio.Event,
        options: RunOptions,
        initial_seq: int | None,
        seq_block_end: int | None,
        kwargs: dict[str, Any],
    ) -> ExecutionContext:
        """Build the execution context one ``run`` call owns."""
        context = ExecutionContext(
            call_id=call_id,
            parent_call_id=parent_call_id,
            root_call_id=root_call_id,
            stream=stream,
            verbose=verbose,
            metadata=metadata
            or EventMetadata(
                icon=self.icon,
                # ``label`` is the decorator-time default; the response/SSE
                # boundary may further refine via the tenant override map.
                display_name=self._resolve_display_name(self.label),
                description=self.description,
            ),
            conversation_id=conversation_id,
            message_id=message_id,
            conversation_history=conversation_history if conversation_history is not None else [],
            cancellation_token=cancellation_token,
            tenant_id=kwargs.get("tenant_id") or get_tenant_id(),
            user_id=kwargs.get("user_id") or get_user_id(),
            persist_trace_phases=options.persist_trace_phases,
            request_started_at=options.request_started_at,
            initial_seq=initial_seq,
            seq_block_end=seq_block_end,
            depth=kwargs.get("depth", 0),
        )
        if options.persist_trace_phases:
            context.add_custom_metric(DEBUG_CAPTURE_METRIC_KEY, True)

        # Default agent/sub-agent textual output to markdown for UI rendering unless explicitly overridden.
        # Tools already provide an explicit content_type via Tool.run().
        if (
            context.metadata
            and not context.metadata.content_type
            and self.role in (ExecutionType.AGENT, ExecutionType.SUB_AGENT)
        ):
            context.metadata = context.metadata.with_content_type("markdown")
        context.metadata = self._metadata_with_contract_fields(context, context.metadata)
        return context

    async def _open_run_lifecycle(
        self, input: str, context: ExecutionContext, state: RunState, options: RunOptions
    ) -> Event | None:
        """Secure seq capacity, then build the START event and open the setup phase before the first yield."""
        execution_start_event = None
        try:
            await ensure_owned_seq_capacity(context)
        except BaseException:
            if state.owns_registration:
                await deregister_call(context.call_id)
            raise
        if context.verbose or context.parent_call_id is None:
            # Create the lifecycle event before the first yield. A caller can
            # take an observable amount of time to request the next event from
            # this generator, and nested setup owns that interval too.
            execution_start_event = Event.start(
                call_id=context.call_id,
                name=self.name,
                role=self._execution_role(context),
                input=input,
                parent_call_id=context.parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
                seq=context.next_seq(),
            )
        state.setup_phase = self._open_execution_setup_phase(
            context, options.execution_started_at, execution_start_event
        )
        return execution_start_event

    @staticmethod
    def _queue_trace_phase(context: ExecutionContext, event: Event) -> asyncio.Task[Any] | None:
        return trace_phases.queue_trace_phase_persistence(context, event)

    def _open_execution_setup_phase(
        self,
        context: ExecutionContext,
        execution_started_at: datetime | None,
        execution_start_event: Event | None,
    ) -> "TracePhase | None":
        """Open the ``prepare_execution`` phase for a nested sub-agent, or a traced nested tool."""
        if context.parent_call_id is None or not (
            self.role == ExecutionType.SUB_AGENT or (self.role == ExecutionType.TOOL and context.persist_trace_phases)
        ):
            return None
        execution_setup_phase = trace_phases.TracePhase.start(context, "prepare_execution", "Prepare execution")
        if execution_started_at is not None:
            execution_setup_phase = replace(
                execution_setup_phase,
                started_at=execution_started_at,
            )
        elif execution_start_event is not None:
            execution_setup_phase = replace(
                execution_setup_phase,
                started_at=execution_start_event.timestamp,
            )
        return execution_setup_phase

    def _close_execution_setup_phase(
        self,
        state: RunState,
        context: ExecutionContext,
        *,
        success: bool = True,
        error_type: str | None = None,
        error_message: str | None = None,
    ) -> Event | None:
        """End the open ``prepare_execution`` phase once; later calls return ``None``."""
        if state.setup_phase is None:
            return None
        phase = state.setup_phase
        state.setup_phase = None
        end_event = phase.end_event(
            context,
            success=success,
            error_type=error_type,
            error_message=error_message,
        )
        self._queue_trace_phase(context, end_event)
        return end_event

    def _fail_execution_setup_phase(self, state: RunState, context: ExecutionContext, exc: BaseException) -> None:
        self._close_execution_setup_phase(
            state,
            context,
            success=False,
            error_type=type(exc).__name__,
            error_message=str(exc),
        )

    async def _abort_run_setup(
        self, state: RunState, context: ExecutionContext, run_trace: RunTrace, exc: BaseException
    ) -> None:
        """Release what setup acquired when it fails before the body runs."""
        self._fail_execution_setup_phase(state, context, exc)
        run_trace.abort_setup(exc)
        if state.owns_registration:
            await deregister_call(context.call_id)

    async def _stream_body_events(
        self, input: str, context: ExecutionContext, state: RunState, kwargs: dict[str, Any]
    ) -> AsyncGenerator[Event, None]:
        """Run ``_do`` and yield the events this execution forwards to its caller."""
        call_id = context.call_id
        async with contextlib.aclosing(self._do(input, context, **kwargs)) as _do_stream:
            while True:
                await ensure_owned_seq_capacity(context)
                try:
                    event = await anext(_do_stream)
                except StopAsyncIteration:
                    break
                setup_end_event = self._close_execution_setup_phase(state, context)
                if setup_end_event is not None:
                    yield setup_end_event
                is_nested_call = event.call_id != call_id

                if context.cancellation_token and context.cancellation_token.is_set():
                    # The tool executor drains the cancelled batch and emits
                    # a terminal ERROR/END per in-flight tool so history/DB
                    # stay consistent. Forward those nested terminal events
                    # before raising — otherwise the client is stranded on a
                    # running spinner until a refresh rehydrates. Everything
                    # else (deltas, progress, this-call events) is dropped so
                    # cancellation responsiveness is preserved.
                    if is_nested_call and event.type in (EventType.ERROR, EventType.END):
                        yield event
                        continue
                    raise OperationCancelled(context.call_id)

                if not is_nested_call:
                    event = replace(event, metadata=self._metadata_with_contract_fields(context, event.metadata))

                content_type = getattr(event.metadata, "content_type", None)
                event_additional_data = getattr(event.metadata, "additional_data", None) or {}
                if self._observe_run_event(event, context, state, content_type, event_additional_data):
                    yield event
                if not is_nested_call and event.type == EventType.ERROR:
                    self.error_count += 1
                    state.record_error_event(event.content)
                    return
                self._accumulate_run_event(event, context, state, content_type, event_additional_data)

            setup_end_event = self._close_execution_setup_phase(state, context)
            if setup_end_event is not None:
                yield setup_end_event

    def _observe_run_event(
        self,
        event: Event,
        context: ExecutionContext,
        state: RunState,
        content_type: Any,
        event_additional_data: dict[str, Any],
    ) -> bool:
        """Record what a body event declares, and return whether to yield it to the client."""
        is_nested_call = event.call_id != context.call_id
        if not is_nested_call:
            state.capture_terminal_outcome(event_additional_data)
        is_live_output_event = bool(event_additional_data.get("live_output")) or is_live_stream_content_type(
            content_type
        )
        is_trace_phase_event = event_additional_data.get("trace_phase") is True

        if (
            is_trace_phase_event
            and event.type == EventType.END
            and event.call_id.startswith(f"{context.call_id}:phase:")
        ):
            self._queue_trace_phase(context, event)

        if event.type in USER_INTERACTION_EVENT_TYPES:
            # Approval/question events always emit
            return True
        if is_nested_call and is_trace_phase_event:
            # Hidden diagnostic spans power trace waterfalls without
            # exposing nested lifecycle noise in the visible timeline.
            return True
        if is_nested_call and is_live_output_event:
            # Nested live progress/result output is public even when
            # ordinary nested lifecycle chatter stays verbose-only.
            return True
        if is_nested_call:
            # Nested events (tools, sub-agents) only emit when verbose=True
            return context.verbose
        if event.type == EventType.DELTA:
            # This execution's DELTA events: yield immediately if streaming,
            # otherwise they're aggregated and included in END event
            return context.stream
        # This execution's START/END/ERROR events always emit
        return True

    def _accumulate_run_event(
        self,
        event: Event,
        context: ExecutionContext,
        state: RunState,
        content_type: Any,
        event_additional_data: dict[str, Any],
    ) -> None:
        """Gather this execution's result and reasoning deltas, and honor segment markers."""
        call_id = context.call_id
        # Always aggregate this execution's result deltas for the final
        # result. Reasoning is a separate output channel: keep it available
        # for root/direct callers, but never concatenate it into the answer
        # string or expose it through a sub-agent's tool response.
        is_tool_called_sub_agent = self.role == ExecutionType.SUB_AGENT and context.parent_call_id is not None
        if event.call_id == call_id and event.type == EventType.DELTA and event.content is not None:
            if event_additional_data.get("guardrail_block") is True:
                state.clear_result()
            if is_reasoning_content_type(content_type):
                if not is_tool_called_sub_agent:
                    state.full_reasoning_result.append(event.content)
            elif not is_live_stream_content_type(content_type):
                state.add_result_delta(event.content)
        # Close the open text segment at the emitter's real per-turn
        # boundary. The agent turn loop stamps ``RESULT_SEGMENT_BOUNDARY_KEY``
        # on its ``text_output`` phase-end event once per text-producing
        # turn, so the next turn's answer starts a fresh segment joined by
        # a blank line rather than fusing into the prior one. That phase-end
        # event carries a nested ``call_id`` (hence not gated on
        # ``is_this_call``) and nests under whichever phase produced the
        # text, so ``parent_call_id`` does not identify the owner. The
        # marker's value is the owning executable's ``call_id``: gate on it
        # so a DESCENDANT sub-agent's own boundary — which streams up
        # through this loop — cannot split this executable's segment at the
        # wrong point.
        elif event_additional_data.get(RESULT_SEGMENT_BOUNDARY_KEY) == call_id:
            state.current_result_segment = None
        elif (
            event_additional_data.get(RESULT_SEGMENT_DISCARD_KEY) == call_id
            and state.current_result_segment is not None
        ):
            state.discard_open_segment()

    def _settle_run_result(self, context: ExecutionContext, state: RunState) -> None:
        """Assemble the final result and settle the outcome once the body finished."""
        state.aggregate_results(self._aggregate_deltas)
        if state.terminal_execution_status is not None:
            state.execution_status = state.terminal_execution_status
            if state.terminal_execution_status != "completed":
                if state.terminal_execution_status == "failed" and state.success and not state.error_counted:
                    self.error_count += 1
                    state.error_counted = True
                state.success = False

        if state.success and state.execution_status == "completed" and context.final_result_override is not None:
            state.final_result = context.final_result_override

        if state.success:
            self.success_count += 1

    def _stop_run(
        self,
        state: RunState,
        context: ExecutionContext,
        execution_status: str,
        error_type: str,
        error_message: str,
    ) -> Event | None:
        """Record a run that stopped without a result; return the failed setup phase's END."""
        state.mark_stopped(execution_status, error_type, error_message)
        return self._close_execution_setup_phase(
            state,
            context,
            success=False,
            error_type=error_type,
            error_message=error_message,
        )

    async def _cancelled_end_event(self, context: ExecutionContext, run_trace: RunTrace, cancel_outcome: str) -> Event:
        """Close the trace, persist the cancellation marker, and build the cancelled END."""
        run_trace.close_trace_span(False)

        await self._persist_terminal_marker(
            context,
            content="",
            status="cancelled",
            metadata={"cancelled": True, "terminal_outcome": cancel_outcome},
        )

        return Event.end(
            call_id=context.call_id,
            result={
                "cancelled": True,
                "status": "cancelled",
                "terminal_outcome": cancel_outcome,
            },
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=(context.metadata or EventMetadata(content_type="json"))
            .with_content_type("json")
            .with_terminal_outcome(cancel_outcome, execution_status="cancelled"),
            seq=context.next_seq(),
        )

    @staticmethod
    async def _preserve_interrupted_join(context: ExecutionContext, state: RunState) -> bool:
        """Park a cancelled foreground join that can resume instead of cancelling it."""

        if await preserve_interrupted_foreground_join(context):
            state.success = False
            state.execution_status = "waiting"
            return True
        return False

    def _fail_run(self, state: RunState, context: ExecutionContext, e: Exception) -> Event | None:
        """Record a body exception as the run's failure; return the failed setup phase's END."""
        state.success = False
        state.execution_status = "failed"
        state.final_result = None
        self.error_count += 1
        state.error_counted = True
        terminal_error_type, terminal_error_message = exception_error_fields(e)
        return self._stop_run(state, context, "failed", terminal_error_type, terminal_error_message)

    async def _failure_error_event(
        self, context: ExecutionContext, run_trace: RunTrace, state: RunState, e: Exception
    ) -> Event:
        """Close the trace, persist the failure marker, and build the ERROR event for a body exception."""
        terminal_error_type = cast(str, state.terminal_error_type)
        terminal_error_message = cast(str, state.terminal_error_message)
        run_trace.close_trace_span(False, terminal_error_type, terminal_error_message)

        report = self._failure_report(
            e, terminal_error_type, terminal_error_message, request_id=context.root_call_id or context.call_id
        )

        await self._persist_terminal_marker(
            context,
            content=error_part_content(report.safe_error_type),
            status="failed",
            metadata=error_part_extra_metadata(
                error_type=report.safe_error_type,
                error_message=report.safe_error_message,
                classification=report.error_classification,
                structured_extras=report.structured_error_info,
            ),
        )

        # Preserve stable keys (error_message/error_type) while adding minimal context
        # for debugging and downstream handling.
        return Event(
            type=EventType.ERROR,
            call_id=context.call_id,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            content={
                "error_message": report.safe_error_message,
                "error_type": report.safe_error_type,
                "error_info": report.structured_error_info,
                **report.error_classification,
                "executable": {
                    "name": self.name,
                    "role": self._execution_role(context).value,
                    "class": f"{self.__class__.__module__}.{self.__class__.__name__}",
                },
            },
            metadata=(context.metadata or EventMetadata(content_type="json")).with_content_type("json"),
            seq=context.next_seq(),
        )

    def _failure_report(
        self, e: Exception, terminal_error_type: str, terminal_error_message: str, *, request_id: str
    ) -> FailureReport:
        """Redact and classify a body exception for its ERROR event and failure marker."""
        error_info = None
        if isinstance(e, FrameworkError):
            try:
                error_info = redact_value(e.to_error_info().model_dump())  # type: ignore[attr-defined]
            except (ValueError, TypeError, RuntimeError):
                error_info = None
        safe_error_type = redact_text(terminal_error_type, max_chars=256)
        safe_error_message = redact_text(terminal_error_message)
        base_error_info = (
            error_info
            if isinstance(error_info, dict)
            else {"error_type": safe_error_type, "error_message": safe_error_message}
        )
        if self.role in (ExecutionType.TOOL, ExecutionType.SUB_TOOL) and base_error_info.get("tool_name") == self.name:
            base_error_info = {**base_error_info, "tool_display_name": self._resolve_display_name(self.label)}
        explicit_retryable = getattr(e, "is_retryable", None)
        if explicit_retryable is None and isinstance(stored_retryable := base_error_info.get("retryable"), bool):
            explicit_retryable = stored_retryable
        error_classification = classify_agent_chat_error(
            error_type=safe_error_type,
            error_message=safe_error_message,
            exc=e,
            request_id=request_id,
            retryable=explicit_retryable,
        )
        # The classifier owns the user-facing wording for the error
        # categories it can phrase actionably (e.g. context-window
        # overflow). Prefer it over the raw provider string so a
        # post-recovery ContextWindowExceededError reaches the user with
        # actionable guidance alongside the recorded failure category.
        classifier_user_message = error_classification.pop("user_message", None)
        if isinstance(classifier_user_message, str) and classifier_user_message:
            safe_error_message = classifier_user_message
        # ``error_info`` is the single structured home for the error's tool
        # identity, inputs, and details. The message/type and the
        # classification (error_source/error_category/retryable/request_id)
        # each live once at the event's top level, so they are not repeated
        # inside ``error_info``.
        structured_error_info = {
            key: base_error_info[key] for key in STRUCTURED_ERROR_INFO_KEYS if base_error_info.get(key)
        }
        return FailureReport(safe_error_type, safe_error_message, structured_error_info, error_classification)

    async def _finalize_run(
        self,
        context: ExecutionContext,
        state: RunState,
        run_trace: RunTrace,
        conversation_history: list[dict[str, Any]] | None,
    ) -> None:
        """Release the run and record its outcome; ``run``'s ``finally`` on every exit path."""
        state.finalization_started_at = datetime.now(timezone.utc)
        if conversation_history is not None and context.conversation_history is not conversation_history:
            conversation_history[:] = context.conversation_history
        state.finalization_start_seq = context.seq_counter

        trace_phase_tasks = context.trace_phase_persistence_tasks
        context.trace_phase_persistence_tasks = []
        if trace_phase_tasks:
            # Keep writes off the hot path, but finish them before the terminal
            # event so timeline rehydration sees the complete waterfall.
            await asyncio.gather(*trace_phase_tasks, return_exceptions=True)

        # Only deregister if we registered (not using parent's token)
        if state.owns_registration:
            await deregister_call(context.call_id)

        duration = time.perf_counter() - run_trace.start_time
        self.request_count += 1
        self.total_duration += duration

        run_trace.finish_llmobs(state, duration)
        run_trace.close_trace_span(
            state.success,
            state.terminal_error_type if state.execution_status == "failed" else None,
            state.terminal_error_message,
        )
        record_execution_metrics(self.name, self._execution_role(context), state, duration)
        self._dispatch_execution_metrics(context, state, duration)

        if state.success:
            state.terminal_metrics = self._success_terminal_metrics(context, duration) if self.enable_metrics else None

        state.finalization_completed_at = datetime.now(timezone.utc)

    def _dispatch_execution_metrics(self, context: ExecutionContext, state: RunState, duration: float) -> None:
        """Write the call's one execution metrics row in the background."""
        # One metrics row per call. The execution body published a finalizer
        # holding everything only it knows (per-turn latency stages, token
        # aggregates, run duration); the terminal outcome is only known here.
        # Invoking it here — rather than letting the body write its own row
        # and adding a second insert for the error — is what keeps failed
        # runs from persisting two rows for the same call_id.
        #
        # Fired in the background: the DB round-trip must not gate the
        # terminal stream events below. The shutdown lifespan drains these
        # tasks so a rolling deploy doesn't lose the row.
        finalize_metrics = context.finalize_execution_metrics
        if finalize_metrics is not None:
            context.finalize_execution_metrics = None
            if self.enable_metrics and state.execution_status != "waiting":
                error_type, error_message = state.redacted_metric_error()
                fire_and_forget(
                    finalize_metrics(success=state.success, error_type=error_type, error_message=error_message),
                    description="agent final execution metrics",
                )
        elif (
            self.enable_metrics
            and not state.success
            and self._execution_role(context) == ExecutionType.AGENT
            and context.parent_call_id is None
            and context.conversation_id
        ):
            # Agent._do publishes its richer finalizer only after run
            # preparation succeeds. Failures before that point (for
            # example an unavailable LLM service, invalid selected tools,
            # or a prompt guardrail rejection) still need one terminal
            # execution_metrics row. Keep this fallback here, where the
            # terminal outcome is known, and only use it when the body did
            # not publish a finalizer so normal runs cannot double-write.
            self._log_early_agent_metrics(context, context.conversation_id, state, duration)

    @staticmethod
    def _log_early_agent_metrics(
        context: ExecutionContext, conversation_id: str, state: RunState, duration: float
    ) -> None:
        llm_metrics = context.get_llm_metrics()
        custom_metrics = dict(context.get_custom_metrics() or {})
        models_used = llm_metrics.get("models_used") or []
        primary_model = custom_metrics.get("primary_model") or (models_used[0] if models_used else "unknown")
        custom_metrics.setdefault("primary_model", primary_model)
        custom_metrics.setdefault("primary_total_tokens", llm_metrics.get("total_tokens", 0))
        custom_metrics.setdefault(
            "primary_context_window_size",
            llm_metrics.get("context_window_size") or 0,
        )
        custom_metrics.setdefault(
            "primary_context_usage_percentage",
            llm_metrics.get("context_usage_percentage") or 0.0,
        )
        error_type, error_message = state.redacted_metric_error()
        fire_and_forget(
            execution_service.ExecutionService.log_execution_metrics(
                call_id=context.call_id,
                conversation_id=conversation_id,
                execution_type=ExecutionType.AGENT,
                metrics=ExecutionMetrics(
                    duration=duration,
                    success=False,
                    error_type=error_type,
                    error_message=error_message,
                    total_tokens=llm_metrics.get("total_tokens", 0),
                    input_tokens=llm_metrics.get("input_tokens", 0),
                    output_tokens=llm_metrics.get("output_tokens", 0),
                    total_cost=llm_metrics.get("total_cost", 0.0),
                    llm_calls=llm_metrics.get("llm_calls", 0),
                    models_used=models_used,
                    context_window_size=llm_metrics.get("context_window_size"),
                    context_usage_percentage=llm_metrics.get("context_usage_percentage"),
                    custom_metrics=custom_metrics,
                ),
            ),
            description="early agent execution metrics",
        )

    @staticmethod
    def _success_terminal_metrics(context: ExecutionContext, duration: float) -> ExecutionMetrics:
        llm_metrics = context.get_llm_metrics()
        return ExecutionMetrics(
            duration=duration,
            success=True,
            error_type=None,
            error_message=None,
            total_tokens=llm_metrics["total_tokens"],
            input_tokens=llm_metrics["input_tokens"],
            output_tokens=llm_metrics["output_tokens"],
            total_cost=llm_metrics["total_cost"],
            llm_calls=llm_metrics["llm_calls"],
            models_used=llm_metrics["models_used"],
            context_window_size=llm_metrics["context_window_size"],
            context_usage_percentage=llm_metrics["context_usage_percentage"],
            custom_metrics=context.get_custom_metrics(),
        )

    async def _finalize_phase_events(self, context: ExecutionContext, state: RunState) -> AsyncGenerator[Event, None]:
        """Yield the ``finalize_execution`` trace phase for a successful agent or traced run."""
        finalization_started_at = state.finalization_started_at
        finalization_completed_at = state.finalization_completed_at
        if not (
            state.success
            and finalization_started_at is not None
            and finalization_completed_at is not None
            and (self.role in (ExecutionType.AGENT, ExecutionType.SUB_AGENT) or context.persist_trace_phases)
        ):
            return
        # No ``parent_call_id`` override: this phase measures ``run``'s ``finally``
        # block, which runs after ``aclosing(self._do(...))`` has closed
        # the body generator. Every phase opened inside ``_do`` is therefore
        # already ended, and the executable call itself is what contains this
        # work — so ``context.call_id`` is the true parent, not a fallback.
        for trace_event in trace_phases.completed_phase_events(
            context,
            name="finalize_execution",
            label="Finalize execution",
            started_at=finalization_started_at,
            ended_at=finalization_completed_at,
            start_seq=state.finalization_start_seq,
            result={"success": state.success},
        ):
            trace_phase_task = self._queue_trace_phase(context, trace_event)
            if trace_phase_task is not None:
                trace_persistence_phase = trace_phases.TracePhase.start(
                    context,
                    "persist_trace_phase",
                    "Persist trace phase",
                    input_data={"phase_name": "finalize_execution"},
                )
                yield trace_persistence_phase.start_event()
                persistence_result = await asyncio.gather(trace_phase_task, return_exceptions=True)
                persistence_error = persistence_result[0] if persistence_result else None
                trace_persistence_end = trace_persistence_phase.end_event(
                    context,
                    result={"phase_name": "finalize_execution"},
                    success=not isinstance(persistence_error, BaseException),
                    error_type=type(persistence_error).__name__
                    if isinstance(persistence_error, BaseException)
                    else None,
                    error_message=str(persistence_error) if isinstance(persistence_error, BaseException) else None,
                )
                await asyncio.gather(
                    trace_phases.persist_trace_phase_completion(context, trace_persistence_end),
                    return_exceptions=True,
                )
                yield trace_persistence_end
            yield trace_event

    async def _terminal_end_event(self, context: ExecutionContext, state: RunState) -> Event:
        """Build the END event that closes a completed run or one with a declared terminal outcome."""
        end_metadata = context.metadata
        if state.terminal_outcome is not None:
            terminal_end_status = state.terminal_execution_status or execution_status_for_terminal_outcome(
                state.terminal_outcome
            )
            end_metadata = (end_metadata or EventMetadata(content_type="json")).with_terminal_outcome(
                state.terminal_outcome,
                execution_status=terminal_end_status,
            )
        if state.terminal_details:
            # ``run`` always sets ``context.metadata`` (with the contract fields) before the body starts.
            cast(EventMetadata, end_metadata).additional_data.update(state.terminal_details)
        await ensure_owned_seq_capacity(context)
        end_event = Event.end(
            call_id=context.call_id,
            result=state.final_result,
            metrics=state.terminal_metrics,
            parent_call_id=context.parent_call_id,
            root_call_id=context.root_call_id,
            metadata=end_metadata,
            seq=context.next_seq(),
        )
        if state.final_reasoning_result is not None and isinstance(end_event.content, dict):
            end_event.content["reasoning_summary"] = state.final_reasoning_result
        return end_event

    async def _persist_terminal_marker(
        self,
        context: ExecutionContext,
        *,
        content: str,
        status: Literal["cancelled", "failed"],
        metadata: dict[str, Any],
    ) -> None:
        if (
            not context.conversation_id
            or self._execution_role(context) != ExecutionType.AGENT
            or context.parent_call_id is not None
            or _has_durable_assistant_message_state(context)
        ):
            return
        # Stable across an uncertain commit/replay; ordinary response parts remain untouched.
        part_id = build_terminal_agent_text_part_id(context.conversation_id, context.call_id, status)
        try:
            await ensure_owned_seq_capacity(context)
            await outbox_service.enqueue_outbox(
                HANDLER_RECORD_AGENT_TEXT_SEGMENT,
                {
                    "conversation_id": context.conversation_id,
                    "call_id": context.call_id,
                    "parent_call_id": None,
                    "root_call_id": context.root_call_id,
                    "part_id": part_id,
                    "content": content,
                    "seq": context.next_seq(),
                    "status": status,
                    "extra_metadata": metadata,
                },
            )
        except RootTurnAuthorityLost:
            # A replaced producer cannot register new transcript writes. Its
            # durable run outcome belongs to the current owner/recovery path.
            return

    def get_performance_stats(self) -> dict[str, Any]:
        """Get performance statistics."""
        return {
            "name": self.name,
            "total_requests": self.request_count,
            "success_count": self.success_count,
            "error_count": self.error_count,
            "success_rate": self.success_count / self.request_count if self.request_count > 0 else 0.0,
            "total_duration": self.total_duration,
            "avg_duration": self.total_duration / self.request_count if self.request_count > 0 else 0.0,
        }

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for API responses.

        Tool display names use the shared resolver. Agent labels remain
        unresolved; HTTP layers apply tenant overrides and agent suffixing.
        """
        # Resolve icon metadata
        icon_metadata = get_icon_metadata(self.icon)

        return {
            "name": self.name,
            "display_name": self._resolve_display_name(self.label),
            "description": self.description,
            "icon": icon_metadata.get("icon"),
            "icon_url": icon_metadata.get("url"),
            "icon_display": icon_metadata.get("display"),
            "role": self.role.value,
            "performance_stats": self.get_performance_stats(),
        }

    @abstractmethod
    async def _do(self, input: str, context: ExecutionContext, **kwargs) -> AsyncGenerator[Event, None]:
        """Execute core business logic. Yield Event.delta() for results."""
        raise NotImplementedError("Subclasses must implement _do method")
        if False:  # pragma: no cover
            yield Event.delta(call_id="noop", content=None)

    def _aggregate_deltas(self, full_result: list[Any]) -> Any:
        """Aggregate delta events into final result."""
        if not full_result:
            return None

        def _aggregate_string_chunks(chunks: list[str]) -> Any:
            joined = "".join(chunks)
            # Agents and sub-agents stream a markdown answer (content_type
            # defaults to markdown for these roles in ``run()``), so the
            # joined string is the answer itself — never a serialized
            # object. Running ``safe_json_loads`` (a full-string strip +
            # fenced-block regex + ``json.loads`` over the entire answer)
            # on every root run is wasted work that gates final-result
            # assembly. Tools/sub-tools legitimately stream JSON results,
            # so the reparse stays for them, unchanged.
            if self.role in (ExecutionType.TOOL, ExecutionType.SUB_TOOL):
                parsed = safe_json_loads(joined)
                # Don't treat valid JSON "null"/"true"/"false"/numbers/strings as a failed parse.
                if parsed is not None:
                    return parsed
                stripped = joined.strip()
                if stripped in {"null", "true", "false"}:
                    return parsed
            return joined

        terminal_chunks = [chunk for chunk in full_result if get_live_stream_content_type(chunk) is None]
        if len(terminal_chunks) != len(full_result):
            if not terminal_chunks:
                raise FrameworkError(
                    "Execution produced only live stream chunks with no terminal result",
                    details={"chunk_count": len(full_result), "execution_name": self.name},
                )
            # Live output is client/progress-only; aggregate the remaining
            # terminal chunks explicitly so tool streams cannot fall back to
            # the old "last structured chunk wins" behavior.
            full_result = terminal_chunks
        if len(full_result) == 1:
            return full_result[0]
        if all(isinstance(c, str) and c for c in full_result):
            return _aggregate_string_chunks(full_result)
        if all(isinstance(c, str) for c in full_result):
            non_empty_chunks = [c for c in full_result if c]
            if not non_empty_chunks:
                return ""
            return _aggregate_string_chunks(non_empty_chunks)
        if self.role in (ExecutionType.TOOL, ExecutionType.SUB_TOOL):
            raise FrameworkError(
                "Execution produced multiple terminal result chunks",
                details={"chunk_count": len(full_result), "execution_name": self.name},
            )
        # All-string streams, including empty deltas, returned above. From
        # here on, strings are only incidental text around structured chunks;
        # fail closed only when more than one structured terminal remains.
        structured_terminal_results = [r for r in full_result if not isinstance(r, str)]
        if not structured_terminal_results:
            return _aggregate_string_chunks([r for r in full_result if isinstance(r, str) and r])
        if len(structured_terminal_results) == 1:
            return structured_terminal_results[0]
        raise FrameworkError(
            "Execution produced multiple structured terminal result chunks",
            details={"chunk_count": len(structured_terminal_results), "execution_name": self.name},
        )
