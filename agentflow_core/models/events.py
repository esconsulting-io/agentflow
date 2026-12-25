"""Streaming event models shared by executables, agents and the trace-phase layer."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from enum import Enum
from typing import TYPE_CHECKING, Any, Literal, cast

from agentflow_core.artifact_authoring import current_artifact_authoring_scope
from agentflow_core.execution_contract import (
    ExecutionType,
    validate_terminal_outcome,
    validate_terminal_outcome_status,
)

if TYPE_CHECKING:
    from agentflow_core.models.executable import ExecutionMetrics


class EventType(str, Enum):
    """Core event types for execution streaming."""

    START = "start"
    DELTA = "delta"
    END = "end"
    ERROR = "error"

    # Approval workflow events
    APPROVAL_REQUIRED = "approval_required"
    APPROVAL_APPROVED = "approval_approved"
    APPROVAL_DENIED = "approval_denied"
    APPROVAL_TIMEOUT = "approval_timeout"
    APPROVAL_CANCELLED = "approval_cancelled"
    APPROVAL_ESCALATED = "approval_escalated"
    APPROVAL_PENDING = "approval_pending"

    # Structured question workflow events
    QUESTION_REQUIRED = "question_required"
    QUESTION_ANSWERED = "question_answered"
    QUESTION_TIMEOUT = "question_timeout"
    INTEGRATION_ACTION = "integration_action"

    REFINEMENT = "refinement"


# Metadata marker an executable emits to close the current result-text segment.
# ``run()`` aggregates this-call text deltas into the final result; an agent turn
# loop streams one answer per turn, so without a boundary the last narration of an
# early turn fuses mid-sentence into the final answer of a later turn. The agent
# stamps this on its per-turn ``text_output`` phase-end event (the real, universal
# turn-text terminus for reasoning and non-reasoning turns alike) so distinct
# turns' text is joined with a blank line instead of concatenated raw.
RESULT_SEGMENT_BOUNDARY_KEY = "result_segment_boundary"
# Retire only the owning executable's open attempt; completed segments survive.
RESULT_SEGMENT_DISCARD_KEY = "result_segment_discard"


USER_INTERACTION_EVENT_TYPES: frozenset[EventType] = frozenset(
    {
        EventType.APPROVAL_REQUIRED,
        EventType.APPROVAL_APPROVED,
        EventType.APPROVAL_DENIED,
        EventType.APPROVAL_TIMEOUT,
        EventType.APPROVAL_CANCELLED,
        EventType.APPROVAL_ESCALATED,
        EventType.APPROVAL_PENDING,
        EventType.QUESTION_REQUIRED,
        EventType.QUESTION_ANSWERED,
        EventType.QUESTION_TIMEOUT,
        EventType.INTEGRATION_ACTION,
    }
)

USER_INTERACTION_WAIT_START_EVENTS: frozenset[EventType] = frozenset(
    {
        EventType.APPROVAL_REQUIRED,
        EventType.QUESTION_REQUIRED,
    }
)


def is_nonblocking_question_content(event_type: str, content: Mapping[str, Any]) -> bool:
    """Whether an interaction payload is a question the agent asked without waiting for its answer."""
    return event_type == EventType.QUESTION_REQUIRED.value and content.get("wait_for_answer") is False


USER_INTERACTION_WAIT_TERMINAL_EVENTS: frozenset[EventType] = frozenset(
    {
        EventType.APPROVAL_APPROVED,
        EventType.APPROVAL_DENIED,
        EventType.APPROVAL_TIMEOUT,
        EventType.APPROVAL_CANCELLED,
        EventType.QUESTION_ANSWERED,
        EventType.QUESTION_TIMEOUT,
    }
)


@dataclass(frozen=True)
class EventMetadata:
    """Metadata for events.

    ``display_name`` is the only human-readable label clients see; it is
    populated by upstream builders (Tool.run, tool_executor, agent run
    loops) from the executable's ``label or name``. The SSE serializer
    and timeline reconstructor render it verbatim — no client-side
    precedence logic. Per-tenant overrides are applied at the response
    boundary, not on the event itself, so an in-flight rename never
    rewrites historical timeline events.
    """

    icon: str | None = None
    display_name: str | None = None
    description: str | None = None
    content_type: str | None = None
    icon_color: str | None = None
    animation_type: str | None = None
    show_prompt_to_user: bool = False
    show_in_timeline: bool = True
    show_in_panel: bool = False
    source_type: str | None = None
    additional_data: dict[str, Any] = field(default_factory=dict)

    def with_content_type(self, content_type: str) -> EventMetadata:
        """Return metadata with specified content_type."""
        if self.content_type == content_type:
            return self
        return replace(self, content_type=content_type)

    def with_description(self, description: str) -> EventMetadata:
        """Return metadata with specified description."""
        if self.description == description:
            return self
        return replace(self, description=description)

    def with_live_output(self, content_type: str) -> EventMetadata:
        """Return metadata marked as inline live progress/result output."""
        base = self.with_content_type(content_type)
        additional_data = dict(base.additional_data or {})
        additional_data["live_output"] = True
        return replace(base, additional_data=additional_data)

    def with_terminal_outcome(
        self,
        outcome: str,
        *,
        execution_status: str | None = None,
    ) -> EventMetadata:
        """Return metadata carrying the exact terminal outcome contract."""
        additional_data = dict(self.additional_data or {})
        additional_data["terminal_outcome"] = validate_terminal_outcome(outcome)
        if execution_status is not None:
            additional_data["execution_status"] = validate_terminal_outcome_status(outcome, execution_status)
        return replace(self, additional_data=additional_data)


@dataclass(frozen=True, slots=True)
class HistoryRewrite:
    """A change to already-sent history that the next model request in this scope follows.

    ``kind`` is ``compaction`` when a compaction rewrote the request (eviction in the
    same window folds into it), otherwise ``eviction``. ``removed_tokens`` counts
    the tokens the change removed from the request as the model receives it.
    """

    kind: Literal["eviction", "compaction"]
    removed_tokens: int


def _delegated_artifact_scope() -> bool:

    scope = current_artifact_authoring_scope()
    return scope is not None and scope.delegated


@dataclass
class Event:
    """Universal event object for streaming execution results."""

    type: EventType
    call_id: str
    parent_call_id: str | None = None
    root_call_id: str | None = None
    content: Any | None = None
    metadata: EventMetadata | None = None
    timestamp: datetime | None = None
    seq: int | None = None  # Sequence number for deterministic ordering
    # Captured when produced, rather than when a queued event is later serialized under its parent's scope.
    _withhold_artifact_snapshots: bool = field(
        default_factory=_delegated_artifact_scope, repr=False, compare=False, kw_only=True
    )

    def __post_init__(self):
        if not isinstance(self.type, EventType):
            raise TypeError("Event.type must be an EventType")
        if self.type in USER_INTERACTION_EVENT_TYPES:
            _ = self.interaction_content
        if self.timestamp is None:
            self.timestamp = datetime.now(timezone.utc)
        # Ensure root_call_id is always set for timeline reconstruction.
        if self.root_call_id is None:
            self.root_call_id = self.call_id

    @property
    def interaction_content(self) -> dict[str, Any]:
        """Return the validated payload for a user-interaction event."""
        if self.type not in USER_INTERACTION_EVENT_TYPES:
            raise ValueError(f"{self.type.value} is not a user-interaction event")
        if type(self.content) is not dict:
            raise TypeError(f"{self.type.value} event content must be a JSON object")
        content = cast(dict[str, Any], self.content)
        request_id = content.get("id")
        if not isinstance(request_id, str) or not request_id or request_id != request_id.strip():
            raise ValueError(f"{self.type.value} event requires content['id'] as a non-empty unpadded string")
        return content

    @property
    def interaction_id(self) -> str:
        """The request id of a user-interaction event: what its wait and its answer are keyed by."""
        return self.interaction_content["id"]

    @property
    def starts_user_interaction_wait(self) -> bool:
        """Whether this event suspends its tool until the user responds."""
        return self.type in USER_INTERACTION_WAIT_START_EVENTS and not is_nonblocking_question_content(
            self.type.value, self.interaction_content
        )

    @classmethod
    def start(
        cls,
        call_id: str,
        name: str,
        role: ExecutionType | str,
        input: Any,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        metadata: EventMetadata | None = None,
        seq: int | None = None,
    ) -> Event:
        """Create a start event."""
        role_value = role.value if isinstance(role, ExecutionType) else str(role)
        return cls(
            EventType.START,
            call_id,
            parent_call_id,
            root_call_id,
            {"name": name, "role": role_value, "input": input},
            (metadata or EventMetadata(content_type="json")).with_content_type("json"),
            seq=seq,
        )

    @classmethod
    def delta(
        cls,
        call_id: str,
        content: Any,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        metadata: EventMetadata | None = None,
        seq: int | None = None,
    ) -> Event:
        """Create a delta event."""
        return cls(EventType.DELTA, call_id, parent_call_id, root_call_id, content, metadata, seq=seq)

    @classmethod
    def end(
        cls,
        call_id: str,
        result: Any = None,
        metrics: ExecutionMetrics | None = None,
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        metadata: EventMetadata | None = None,
        seq: int | None = None,
    ) -> Event:
        """Create an end event."""
        content = {"result": result, **(metrics.to_dict() if metrics else {})}
        if metadata and metadata.content_type:
            resolved_metadata = metadata
        else:
            if isinstance(result, (dict, list)):
                inferred = "json"
            elif isinstance(result, str):
                inferred = "markdown"
            else:
                inferred = "text"
            resolved_metadata = (metadata or EventMetadata()).with_content_type(inferred)
        return cls(EventType.END, call_id, parent_call_id, root_call_id, content, resolved_metadata, seq=seq)

    @classmethod
    def error(
        cls,
        call_id: str,
        error_message: str,
        error_type: str = "ExecutionError",
        parent_call_id: str | None = None,
        root_call_id: str | None = None,
        metadata: EventMetadata | None = None,
        seq: int | None = None,
        details: dict[str, Any] | None = None,
    ) -> Event:
        """Create an error event."""
        return cls(
            EventType.ERROR,
            call_id,
            parent_call_id,
            root_call_id,
            {
                "error_message": error_message,
                "error_type": error_type,
                **({"details": details} if details else {}),
            },
            (metadata or EventMetadata(content_type="json")).with_content_type("json"),
            seq=seq,
        )


def get_end_event_result(event: Any) -> tuple[bool, Any]:
    """Return ``(True, result)`` for END events that carry the executable result payload."""
    if (
        isinstance(event, Event)
        and event.type == EventType.END
        and isinstance(event.content, dict)
        and "result" in event.content
    ):
        return True, event.content["result"]
    return False, None
