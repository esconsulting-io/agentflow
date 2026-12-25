"""Diagnostic phase events for agent execution traces."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
import contextvars
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import TYPE_CHECKING, Any, TypeGuard

from agentflow_core.agent_chat_error_classifier import classify_agent_chat_error
from agentflow_core.execution.recording import ExecutionService
from agentflow_core.llm.llm_clock import llm_clock
from agentflow_core.models.events import Event, EventMetadata, EventType
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.async_tasks import fire_and_forget
from agentflow_core.utils.json_types import json_object_arg

if TYPE_CHECKING:
    from agentflow_core.models.executable import ExecutionContext

TRACE_PHASE_ROLE = "phase"
TRACE_PHASE_EXCEPTION_EVENTS_ATTR = "_agentflow_trace_phase_events"

# Call ids of the phases currently open around the running code, outermost
# first. A phase entered inside another phase's ``with`` block is a child of it,
# so it parents to the innermost open phase rather than to the agent call —
# without this every phase lands as a peer and a parent reads as its child's
# sibling in the trace.
#
# This is a ContextVar rather than a list on the recorder because sibling
# phases run concurrently: ``_build_run_state`` gathers the response-chain load
# and memory management as separate tasks, and each task must inherit the stack
# as it stood when the task was created instead of observing whatever the other
# task has since pushed. ``asyncio`` copies the context per task, which gives
# exactly that.
_OPEN_PHASE_CALL_IDS: contextvars.ContextVar[tuple[str, ...]] = contextvars.ContextVar(
    "agentflow_open_trace_phase_call_ids", default=()
)


def _public_phase_error_message(error_type: str | None, error_message: str) -> str:
    """Phase error text safe to send to clients.

    Provider errors get the classifier's fixed wording, because a provider's own
    message can carry key or account identifiers. Other errors keep their
    redacted message as the diagnostic detail.
    """
    classification = classify_agent_chat_error(error_type=error_type, error_message=error_message)
    if classification["error_source"] != "provider":
        return redact_text(error_message)
    return classification.get("user_message") or "The model provider request failed."


def _now() -> datetime:
    return llm_clock().utcnow()


def _duration_seconds(started_at: datetime, ended_at: datetime) -> float:
    return max(0.0, (ended_at - started_at).total_seconds())


def _phase_metadata(name: str, label: str) -> EventMetadata:
    return EventMetadata(
        display_name=label,
        content_type="json",
        show_in_timeline=False,
        show_in_panel=False,
        additional_data={
            "label": label,
            "role": TRACE_PHASE_ROLE,
            "call_type": TRACE_PHASE_ROLE,
            "executable_type": TRACE_PHASE_ROLE,
            "executable_name": name,
            "trace_phase": True,
            "phase_name": name,
        },
    )


@dataclass(frozen=True)
class TracePhase:
    """A start/end pair representing one internal runtime phase."""

    call_id: str
    name: str
    label: str
    parent_call_id: str | None
    root_call_id: str | None
    started_at: datetime
    start_seq: int
    input_data: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def start(
        cls,
        context: ExecutionContext,
        name: str,
        label: str,
        *,
        input_data: dict[str, Any] | None = None,
        parent_call_id: str | None = None,
    ) -> TracePhase:
        start_seq = context.next_seq()
        safe_name = name.replace(" ", "_")
        return cls(
            call_id=f"{context.call_id}:phase:{start_seq}:{safe_name}",
            name=name,
            label=label,
            parent_call_id=parent_call_id if parent_call_id is not None else context.call_id,
            root_call_id=context.root_call_id,
            started_at=_now(),
            start_seq=start_seq,
            input_data=dict(json_object_arg(input_data, "input_data")),
        )

    def start_event(self) -> Event:
        return Event(
            type=EventType.START,
            call_id=self.call_id,
            parent_call_id=self.parent_call_id,
            root_call_id=self.root_call_id,
            content={"name": self.name, "role": TRACE_PHASE_ROLE, "input": self.input_data},
            metadata=_phase_metadata(self.name, self.label),
            timestamp=self.started_at,
            seq=self.start_seq,
        )

    def end_event(
        self,
        context: ExecutionContext,
        *,
        result: dict[str, Any] | None = None,
        success: bool = True,
        error_type: str | None = None,
        error_message: str | None = None,
        ended_at: datetime | None = None,
    ) -> Event:
        completed_at = ended_at or _now()
        payload: dict[str, Any] = {
            "started_at": self.started_at.isoformat(),
            "start_seq": self.start_seq,
            "input": self.input_data,
            "result": dict(json_object_arg(result, "result")),
            "duration": _duration_seconds(self.started_at, completed_at),
            "success": success,
        }
        if error_type:
            payload["error_type"] = error_type
        if error_message:
            payload["error_message"] = _public_phase_error_message(error_type, error_message)

        if context.seq_counter <= self.start_seq:
            context.seq_counter = self.start_seq + 1

        return Event(
            type=EventType.END,
            call_id=self.call_id,
            parent_call_id=self.parent_call_id,
            root_call_id=self.root_call_id,
            content=payload,
            metadata=_phase_metadata(self.name, self.label),
            timestamp=completed_at,
            seq=context.next_seq(),
        )


def is_trace_phase_event(event: Event) -> bool:
    return bool(
        event.metadata and event.metadata.additional_data and event.metadata.additional_data.get("trace_phase") is True
    )


def queue_trace_phase_persistence(context: ExecutionContext, event: Event) -> asyncio.Task[Any] | None:
    """Queue one completed phase write for the owning executable."""
    if (
        event.type != EventType.END
        or not context.persist_trace_phases
        or not context.conversation_id
        or not is_trace_phase_event(event)
    ):
        return None
    if event.call_id in context.trace_phase_persistence_call_ids:
        return None
    context.trace_phase_persistence_call_ids.add(event.call_id)
    task = fire_and_forget(
        persist_trace_phase_completion(context, event),
        description="trace phase persistence",
    )
    context.trace_phase_persistence_tasks.append(task)
    return task


def _is_int_not_bool(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _trace_phase_event_sort_key(event: Event) -> tuple[int, str]:
    return (
        event.seq if _is_int_not_bool(event.seq) else 2**31 - 1,
        # A string sort sentinel that orders untimed events last; it is never compared as a datetime.
        event.timestamp.isoformat() if isinstance(event.timestamp, datetime) else datetime.max.isoformat(),  # noqa: DTZ901
    )


def trace_phase_events_from_exception(exc: BaseException) -> list[Event]:
    events = getattr(exc, TRACE_PHASE_EXCEPTION_EVENTS_ATTR, None)
    if not isinstance(events, list):
        return []
    return [event for event in events if isinstance(event, Event)]


def _parse_event_datetime(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


async def persist_trace_phase_completion(context: ExecutionContext, event: Event) -> None:
    """Persist a completed phase event for timeline rehydration without affecting execution flow."""
    if (
        event.type != EventType.END
        or not context.persist_trace_phases
        or not context.conversation_id
        or not is_trace_phase_event(event)
    ):
        return
    metadata = event.metadata
    if metadata is None or not isinstance(event.content, dict):
        return

    phase_name = metadata.additional_data.get("phase_name")
    if not isinstance(phase_name, str) or not phase_name:
        return
    label = metadata.display_name or metadata.additional_data.get("label")
    if not isinstance(label, str) or not label:
        return
    started_at = event.content.get("started_at")
    start_seq = event.content.get("start_seq")
    end_seq = event.seq if _is_int_not_bool(event.seq) else None
    if not isinstance(started_at, str) or not _is_int_not_bool(start_seq) or event.timestamp is None:
        return
    parsed_started_at = _parse_event_datetime(started_at)
    if parsed_started_at is None:
        return

    input_data = event.content.get("input")
    if not isinstance(input_data, dict):
        return
    result_data = event.content.get("result")
    if not isinstance(result_data, dict):
        return

    success = event.content.get("success")
    if not isinstance(success, bool):
        return
    error_info = None
    if not success:
        error_info = {
            "error_type": event.content.get("error_type") or "TracePhaseError",
            "error_message": event.content.get("error_message") or "Trace phase failed.",
        }

    await ExecutionService.record_trace_phase(
        conversation_id=context.conversation_id,
        call_id=event.call_id,
        parent_call_id=event.parent_call_id,
        root_call_id=event.root_call_id,
        phase_name=phase_name,
        label=label,
        seq=start_seq,
        response_seq=end_seq,
        started_at=parsed_started_at,
        completed_at=event.timestamp,
        input_data=input_data,
        output_data={
            "result": result_data,
            "duration": event.content.get("duration"),
            "success": success,
        },
        error_info=error_info,
        status="completed" if success else "failed",
        display_metadata={
            "label": label,
            "display_name": label,
            "content_type": "json",
            "show_in_timeline": False,
            "show_in_panel": False,
        },
        extra_metadata={
            "role": TRACE_PHASE_ROLE,
            "call_type": TRACE_PHASE_ROLE,
            "executable_type": TRACE_PHASE_ROLE,
            "executable_name": phase_name,
            "trace_phase": True,
            "phase_name": phase_name,
        },
    )


class EnclosingTracePhase:
    """The innermost trace phase that stayed open across every sampled moment.

    ``completed_phase_events`` synthesizes a phase from start/end timestamps
    recorded while the work ran, long after that work finished. Choosing a
    parent when the phase is *constructed* would name whatever happens to be
    open then, not what actually contained the work.

    Feed every emitted event through ``observe`` and call ``sample`` at each
    moment the recorded interval covers. ``call_id`` is then the innermost
    phase whose own open interval spans the whole recorded interval: a phase
    that closed part-way through is dropped rather than becoming a parent that
    ends before its child does.
    """

    __slots__ = ("_open", "_enclosing")

    def __init__(self) -> None:
        self._open: list[str] = []
        self._enclosing: list[str] | None = None

    def observe(self, event: Event) -> None:
        if not is_trace_phase_event(event):
            return
        if event.type == EventType.START:
            self._open.append(event.call_id)
        elif event.type == EventType.END and event.call_id in self._open:
            self._open.remove(event.call_id)

    def sample(self) -> None:
        if self._enclosing is None:
            self._enclosing = list(self._open)
            return
        still_open = set(self._open)
        while self._enclosing and self._enclosing[-1] not in still_open:
            self._enclosing.pop()

    @property
    def call_id(self) -> str | None:
        return self._enclosing[-1] if self._enclosing else None


def completed_phase_events(
    context: ExecutionContext,
    *,
    name: str,
    label: str,
    started_at: datetime | None,
    ended_at: datetime | None,
    start_seq: int | None,
    result: dict[str, Any] | None = None,
    end_additional_data: dict[str, Any] | None = None,
    parent_call_id: str | None = None,
) -> list[Event]:
    if started_at is None or ended_at is None or not _is_int_not_bool(start_seq):
        return []

    if context.seq_counter <= start_seq:
        context.seq_counter = start_seq + 1
    phase_start_seq = context.next_seq()
    phase = TracePhase(
        call_id=f"{context.call_id}:phase:{phase_start_seq}:{name.replace(' ', '_')}",
        name=name,
        label=label,
        parent_call_id=parent_call_id if parent_call_id is not None else context.call_id,
        root_call_id=context.root_call_id,
        started_at=started_at,
        start_seq=phase_start_seq,
        input_data={},
    )
    end_event = phase.end_event(context, result=result, ended_at=ended_at)
    end_metadata = end_event.metadata
    if end_additional_data and end_metadata is not None:
        end_event = replace(
            end_event,
            metadata=replace(end_metadata, additional_data={**end_metadata.additional_data, **end_additional_data}),
        )
    return [phase.start_event(), end_event]


@dataclass
class TracePhaseRecorder:
    """Collect phase events for work that finishes before streaming starts."""

    context: ExecutionContext
    events: list[Event] = field(default_factory=list)

    @contextmanager
    def capture(
        self,
        name: str,
        label: str,
        *,
        input_data: dict[str, Any] | None = None,
        result: dict[str, Any] | None = None,
        parent_call_id: str | None = None,
    ) -> Iterator[TracePhase]:
        open_phase_call_ids = _OPEN_PHASE_CALL_IDS.get()
        # An explicit ``parent_call_id`` wins so a phase recorded across an
        # await boundary (the memory manager's, handed the phase it belongs to)
        # can still name its parent. Otherwise the enclosing phase owns it, and
        # ``TracePhase.start`` falls back to the agent call when none is open.
        effective_parent_call_id = parent_call_id
        if effective_parent_call_id is None and open_phase_call_ids:
            effective_parent_call_id = open_phase_call_ids[-1]
        phase = TracePhase.start(
            self.context, name, label, input_data=input_data, parent_call_id=effective_parent_call_id
        )
        stack_token = _OPEN_PHASE_CALL_IDS.set((*open_phase_call_ids, phase.call_id))
        success = True
        error_type: str | None = None
        error_message: str | None = None
        caught_exc: BaseException | None = None
        try:
            yield phase
        except (Exception, asyncio.CancelledError, GeneratorExit) as exc:
            success = False
            error_type = type(exc).__name__
            error_message = redact_text(str(exc))
            caught_exc = exc
            raise
        finally:
            _OPEN_PHASE_CALL_IDS.reset(stack_token)
            self.events.append(phase.start_event())
            self.events.append(
                phase.end_event(
                    self.context,
                    result=result,
                    success=success,
                    error_type=error_type,
                    error_message=error_message,
                )
            )
            if caught_exc is not None:
                setattr(
                    caught_exc,
                    TRACE_PHASE_EXCEPTION_EVENTS_ATTR,
                    sorted(self.events, key=_trace_phase_event_sort_key),
                )
