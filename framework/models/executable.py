"""
Executable base class and event system for tools, agents, and sub-agents.

Execution lifecycle management and event streaming.
LLM features and retry logic handled by dedicated modules.
"""

from abc import ABC, abstractmethod
import asyncio
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Coroutine, Mapping
import contextlib
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from decimal import Decimal
from enum import Enum
import time
from typing import TYPE_CHECKING, Any, Literal, TypedDict, cast
import uuid

from config import environment as envvars
from config.settings import DEFAULT_EXECUTABLE_TIMEOUT
from framework.agents.display_name import resolve_tool_display_name
from framework.artifacts.child_drafts import current_artifact_authoring_scope
from framework.billing.execution_charges import canonical_decimal
from framework.budget.context import BudgetContext
from framework.cancellation import OperationCancelled, deregister_call, register_call
from framework.context.tool_context import get_tenant_id, get_user_id
from framework.context_usage import PRIVATE_CONTEXT_USAGE_METRIC_KEYS
from framework.exceptions import FrameworkError
from framework.execution.approval_dispatch import ApprovalDispatchParked
from framework.execution.background_turn_priority import BackgroundTurnDeferred
from framework.execution.delegation_events import DelegationParked
from framework.execution.runtime_context import RuntimeContext
from framework.logging.enhanced_logger import get_logger
from framework.models.enums import ExecutionType
from framework.models.saved_agent_definition import SavedAgentDefinition
from framework.observability import llmobs, tracing
from framework.observability.llmobs import build_llmobs_context_tags, mark_llmobs_span_error
from framework.observability.metrics import MetricsClient
from framework.observability.request_debug import DEBUG_CAPTURE_METRIC_KEY
from framework.security.redaction import redact_text, redact_value
from framework.services import outbox_service
from framework.services.agent_chat_error_classifier import (
    STRUCTURED_ERROR_INFO_KEYS,
    classify_agent_chat_error,
    error_part_extra_metadata,
)
from framework.services.conversation_root_turn_service import RootTurnAuthorityLost
from framework.services.execution_contract import (
    TERMINAL_DETAIL_KEYS,
    build_terminal_agent_text_part_id,
    execution_status_for_terminal_outcome,
    terminal_outcome_from_metadata,
    validate_terminal_outcome,
    validate_terminal_outcome_status,
)
from framework.tools.progress import get_live_stream_content_type, is_live_stream_content_type
from framework.utils.async_tasks import fire_and_forget
from framework.utils.icon_resolver import get_icon_metadata
from framework.utils.serialization import safe_json_loads

if TYPE_CHECKING:
    from framework.citations.egress import CitationInvocation
    from framework.observability.llmobs import LLMObsSpanHandle

logger = get_logger()


class SeqBlockExhausted(FrameworkError):
    """A context ran out of its owned conversation seq block.

    Writing past the block would take seqs the database hands to other
    writers, so the run fails instead of colliding or misordering rows.
    """

    def __init__(self, call_id: str, seq_block_end: int):
        super().__init__(f"Execution {call_id} exhausted its owned conversation seq block ending at {seq_block_end}")
        self.call_id = call_id
        self.seq_block_end = seq_block_end


def is_reasoning_content_type(content_type: Any) -> bool:
    """Return whether an event content type names the private reasoning channel.

    Treat ASCII case drift as private rather than visible; leaking reasoning is worse than dropping malformed text.
    """
    return isinstance(content_type, str) and content_type.lower() == "reasoning"


def _has_durable_assistant_message_state(context: "ExecutionContext") -> bool:
    return bool(
        context.assistant_message_state_part_id
        and context.assistant_message_state in {"streaming", "failed_partial", "cancelled_partial"}
    )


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

    def with_content_type(self, content_type: str) -> "EventMetadata":
        """Return metadata with specified content_type."""
        if self.content_type == content_type:
            return self
        return replace(self, content_type=content_type)

    def with_description(self, description: str) -> "EventMetadata":
        """Return metadata with specified description."""
        if self.description == description:
            return self
        return replace(self, description=description)

    def with_live_output(self, content_type: str) -> "EventMetadata":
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
    ) -> "EventMetadata":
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


@dataclass
class ExecutionContext:
    """
    Context for execution with metrics collection.

    Attributes:
        call_id: Unique identifier for this execution.
        parent_call_id: Parent execution ID for nested calls.
        root_call_id: Root execution ID for the entire call chain.
        stream: Controls response delivery mode.
            - True: DELTA events are yielded immediately as they occur (streaming).
            - False: DELTA events are aggregated and sent in the final END event.
        verbose: Controls visibility of nested execution events (tools, sub-agents).
            - True: All nested START/DELTA/END events are emitted to the client.
            - False: Nested events are suppressed; only this execution's events are emitted.
            Note: Approval/question events always emit regardless of this setting.
    """

    call_id: str
    parent_call_id: str | None = None
    root_call_id: str | None = None
    stream: bool = True
    verbose: bool = False
    metadata: EventMetadata | None = None
    conversation_id: str | None = None
    message_id: str | None = None
    conversation_history: list[dict[str, Any]] = field(default_factory=list)
    observed_part_seqs: set[int] = field(default_factory=set, kw_only=True)
    guardrail_dialogue: tuple[dict[str, str], ...] = field(default=(), repr=False)
    # The result a run reports when it completes without producing new text.
    final_result_override: str | None = None
    saved_agent_definition: SavedAgentDefinition | None = field(default=None, repr=False, kw_only=True)
    citation_invocation: "CitationInvocation | None" = field(default=None, repr=False)
    cancellation_token: asyncio.Event | None = None
    bearer_token: str | None = None
    tenant_id: str | None = None
    user_id: str | None = None
    budget_context: BudgetContext | None = None
    assistant_message_state_part_id: str | None = None
    assistant_message_state: str | None = None
    persist_trace_phases: bool = False
    trace_phase_persistence_tasks: list[asyncio.Task[Any]] = field(default_factory=list, repr=False)
    trace_phase_persistence_call_ids: set[str] = field(default_factory=set, repr=False)
    # ``time.perf_counter()`` stamped when the HTTP request was received, so the
    # run can measure user-perceived TTFT across the whole request rather than
    # only the provider stream window. Set on request-backed root runs; ``None``
    # for sub-agents, workers, and batch runs, which have no user waiting on a
    # first token.
    request_started_at: float | None = None
    # Published by the execution body when it has metrics worth persisting, and
    # invoked exactly once by ``Executable.run``'s ``finally`` with the terminal
    # outcome. The body knows the metrics but not how the run ended; run() knows
    # how it ended but not the metrics. Handing a finalizer across that seam is
    # what keeps a call to exactly one metrics row.
    finalize_execution_metrics: Callable[..., Coroutine[Any, Any, None]] | None = None

    class LLMMetrics(TypedDict):
        total_tokens: int
        input_tokens: int
        output_tokens: int
        total_cost: Decimal
        llm_calls: int
        models_used: set[str]
        context_window_size: int | None
        context_usage_percentage: float | None

    metrics_collector: "ExecutionContext.LLMMetrics" = field(
        default_factory=lambda: {
            "total_tokens": 0,
            "input_tokens": 0,
            "output_tokens": 0,
            "total_cost": Decimal(0),
            "llm_calls": 0,
            "models_used": set(),
            "context_window_size": None,
            "context_usage_percentage": None,
        }
    )
    custom_metrics: dict[str, Any] = field(default_factory=dict)
    seq_counter: int = field(default=0)
    depth: int = field(default=0)
    initial_seq: int | None = field(default=None)
    # Exclusive end of the conversation seq block this context owns. Every seq
    # ``next_seq`` hands out must come from that block; ``None`` means the
    # context's range is not bounded by a reservation it tracks.
    seq_block_end: int | None = field(default=None)
    _seq_rollover_lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False, compare=False)
    # The resolved LLM model for this run, set by the owning Agent before tool
    # execution. Tool-executor compaction reads this so the per-call token
    # ceiling applies even when no per-execute ``model`` override is passed.
    active_model: str | None = field(default=None)
    # The history change the next recorded model request follows; read once by
    # the usage recorder for that request.
    history_rewrite: HistoryRewrite | None = field(default=None)

    def __post_init__(self):
        if self.initial_seq is not None:
            self.seq_counter = self.initial_seq
        if self.seq_block_end is not None and (self.initial_seq is None or self.seq_counter >= self.seq_block_end):
            raise ValueError("seq_block_end requires an initial_seq inside the owned block")
        if self.root_call_id is None:
            self.root_call_id = self.call_id

    @property
    def execution_role(self) -> ExecutionType:
        """Position-based role for this execution, keyed on depth not agent type.

        ``AGENT`` at the conversation root (``depth == 0``) — the agent powering
        the chat, whether MainAgent or a sub-agent chosen as the root — and
        ``SUB_AGENT`` for a delegated execution (``depth > 0``). ``depth`` starts
        at 0 on construction and is only incremented by the tool executor when
        dispatching a sub-agent.
        """
        return ExecutionType.AGENT if self.depth == 0 else ExecutionType.SUB_AGENT

    def note_history_rewrite(self, kind: Literal["eviction", "compaction"], removed_tokens: int) -> None:
        """Record a history change for the next model request, folding it into one not yet recorded."""
        pending = self.history_rewrite
        if pending is not None:
            kind = "compaction" if "compaction" in (kind, pending.kind) else "eviction"
            removed_tokens += pending.removed_tokens
        self.history_rewrite = HistoryRewrite(kind=kind, removed_tokens=removed_tokens)

    def take_history_rewrite(self) -> HistoryRewrite | None:
        """Return the history change the current model request follows, and clear it."""
        rewrite = self.history_rewrite
        self.history_rewrite = None
        return rewrite

    def next_seq(self) -> int:
        """Get the next sequence number and increment the counter.

        Safe to call from concurrent asyncio tasks sharing the same context:
        the read-increment is synchronous with no await between read and write,
        so CPython's single-threaded event loop cannot interleave it.
        """
        current = self.seq_counter
        if self.seq_block_end is not None and current >= self.seq_block_end:
            raise SeqBlockExhausted(self.call_id, self.seq_block_end)
        self.seq_counter += 1
        return current

    def add_llm_metrics(
        self,
        input_tokens: int,
        output_tokens: int,
        cost: Decimal | int | float,
        model: str,
        context_window_size: int | None = None,
        context_usage_percentage: float | None = None,
    ):
        """Add LLM usage metrics."""
        self.metrics_collector["input_tokens"] += input_tokens
        self.metrics_collector["output_tokens"] += output_tokens
        self.metrics_collector["total_tokens"] += input_tokens + output_tokens
        self.metrics_collector["total_cost"] += cost if isinstance(cost, Decimal) else Decimal(str(cost))
        self.metrics_collector["llm_calls"] += 1
        self.metrics_collector["models_used"].add(model)
        if context_window_size is not None:
            self.metrics_collector["context_window_size"] = context_window_size
        if context_usage_percentage is not None:
            self.metrics_collector["context_usage_percentage"] = context_usage_percentage

    def get_llm_metrics(self) -> dict[str, Any]:
        """Get aggregated LLM metrics."""
        return {
            "total_tokens": self.metrics_collector["total_tokens"],
            "input_tokens": self.metrics_collector["input_tokens"],
            "output_tokens": self.metrics_collector["output_tokens"],
            "total_cost": self.metrics_collector["total_cost"],
            "llm_calls": self.metrics_collector["llm_calls"],
            "models_used": list(self.metrics_collector["models_used"]),
            "context_window_size": self.metrics_collector["context_window_size"],
            "context_usage_percentage": self.metrics_collector["context_usage_percentage"],
        }

    def add_custom_metric(self, key: str, value: Any):
        self.custom_metrics[key] = value

    def get_custom_metrics(self) -> dict[str, Any]:
        return self.custom_metrics


async def reserve_owned_seq_block(conversation_id: str) -> tuple[int, int]:
    """Reserve a fresh seq block for a run that will build its own context.

    Returns ``(start, end)``; the run passes ``initial_seq`` inside the block
    and ``seq_block_end=end`` so every seq it emits is one it owns.
    """
    from framework.services.conversation_service import (  # noqa: PLC0415  # LAYER-1: cycle via framework.services.conversation_service
        ConversationService,
    )

    block_size = ConversationService.DEFAULT_SEQ_BLOCK_SIZE
    start = await ConversationService.reserve_conversation_part_seq_block(conversation_id, block_size=block_size)
    return start, start + block_size


async def adopt_owned_seq_block(context: ExecutionContext, *, child_block_size: int = 0) -> int:
    """Reserve a fresh conversation seq block and make the context write from it.

    One reservation covers ``child_block_size`` leading seqs handed to a child
    dispatch plus the context's own ``DEFAULT_SEQ_BLOCK_SIZE`` block after them,
    so a dispatching parent never writes into a range the database hands to the
    next reservation. Returns the reservation start.

    Concurrent adoptions on one context (parallel sibling dispatches) each
    reserve a later block; a context already writing from a later block keeps
    it, because moving back would order its next rows before rows it wrote.
    """
    from framework.services.conversation_service import (  # noqa: PLC0415  # LAYER-1: cycle via framework.services.conversation_service
        ConversationService,
    )

    if not context.conversation_id:
        raise ValueError("adopt_owned_seq_block requires a conversation_id")
    if type(child_block_size) is not int or child_block_size < 0:
        raise ValueError("child_block_size must be a non-negative integer")
    block_size = ConversationService.DEFAULT_SEQ_BLOCK_SIZE
    reservation_start = await ConversationService.reserve_conversation_part_seq_block(
        context.conversation_id, block_size=child_block_size + block_size
    )
    owned_start = reservation_start + child_block_size
    if owned_start >= context.seq_counter:
        context.seq_counter = owned_start
        context.seq_block_end = owned_start + block_size
    return reservation_start


async def ensure_owned_seq_capacity(context: ExecutionContext) -> None:
    """Renew a bounded producer's range before its next event/phase burst.

    Allocation is asynchronous; synchronous builders still refuse an unowned
    seq. The half-block reserve covers queued progress and concurrent phase
    finalizers while a reservation is in flight. Only one rollover per context
    queries at a time, and child adoption retains its monotonic-range check.
    """
    if context.conversation_id is None or context.seq_block_end is None:
        return
    from framework.services.conversation_service import (  # noqa: PLC0415  # LAYER-1: cycle via framework.services.conversation_service
        ConversationService,
    )

    reserve = max(1, ConversationService.DEFAULT_SEQ_BLOCK_SIZE // 2)
    if context.seq_block_end - context.seq_counter >= reserve:
        return
    async with context._seq_rollover_lock:
        while context.seq_block_end - context.seq_counter < reserve:
            await adopt_owned_seq_block(context)


@dataclass
class ExecutionMetrics:
    """Metrics for execution performance and LLM usage."""

    duration: float | None = None
    success: bool = True
    error_type: str | None = None
    error_message: str | None = None
    total_tokens: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_cost: Decimal = field(default_factory=lambda: Decimal(0))
    llm_calls: int = 0
    models_used: list[str] | None = None
    context_window_size: int | None = None
    context_usage_percentage: float | None = None
    custom_metrics: dict[str, Any] | None = None
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))

    def __post_init__(self):
        if not isinstance(self.total_cost, Decimal):
            self.total_cost = Decimal(str(self.total_cost))
        if self.models_used is None:
            self.models_used = []
        if self.custom_metrics is None:
            self.custom_metrics = {}

    def to_dict(self) -> dict[str, Any]:
        """Convert to dictionary for event content."""
        public_custom_metrics = dict(self.custom_metrics or {})
        for key in PRIVATE_CONTEXT_USAGE_METRIC_KEYS:
            public_custom_metrics.pop(key, None)
        return {
            "duration": self.duration,
            "success": self.success,
            "error_type": self.error_type,
            "error_message": self.error_message,
            "total_tokens": self.total_tokens,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            # The SPA reads total_cost as a number (ExecutionMetricFromDB, and
            # useUnifiedStream assigns it straight to metadata.cost, which every
            # reader takes through `typeof value === 'number'`). Keep the legacy
            # field numeric and carry the exact value in the `*_exact` companion,
            # the same split app/endpoints/decimal_response.py makes.
            "total_cost": float(self.total_cost),
            "total_cost_exact": canonical_decimal(self.total_cost),
            "llm_calls": self.llm_calls,
            "models_used": self.models_used,
            "context_window_size": self.context_window_size,
            "context_usage_percentage": self.context_usage_percentage,
            "custom_metrics": public_custom_metrics,
            "timestamp": self.timestamp.isoformat(),
        }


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
    ) -> "Event":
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
    ) -> "Event":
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
    ) -> "Event":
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
    ) -> "Event":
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


def progress_delta_event(payload: Any, context: ExecutionContext) -> Event:
    """Wrap a live progress payload as an ``Event.delta``."""
    live_metadata = (context.metadata or EventMetadata()).with_live_output(payload.type)
    return Event.delta(
        call_id=context.call_id,
        content=payload.model_dump(exclude_none=True),
        parent_call_id=context.parent_call_id,
        root_call_id=context.root_call_id,
        metadata=live_metadata,
        seq=context.next_seq(),
    )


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
            # The agents package imports Executable, so load its resolver only
            # after module initialization to avoid an import cycle.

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

    def _metadata_with_contract_fields(self, metadata: EventMetadata | None = None) -> EventMetadata:
        """Attach stable executable identity fields to public event metadata."""
        base = metadata or EventMetadata()
        role_value = self.role.value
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

    def _event_with_contract_metadata(self, event: Event) -> Event:
        """Attach this executable's identity contract to one of its own events."""
        return replace(event, metadata=self._metadata_with_contract_fields(event.metadata))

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

        if verbose is None:
            verbose = self.verbose
        persist_trace_phases = kwargs.pop("persist_trace_phases", False)
        if type(persist_trace_phases) is not bool:
            raise ValueError("persist_trace_phases must be a boolean")
        request_started_at = kwargs.pop("request_started_at", None)
        if request_started_at is not None and type(request_started_at) is not float:
            raise ValueError("request_started_at must be a float perf_counter stamp or None")
        execution_started_at = kwargs.pop("execution_started_at", None)
        if execution_started_at is not None and not isinstance(execution_started_at, datetime):
            raise ValueError("execution_started_at must be a datetime or None")
        if execution_started_at is not None and execution_started_at.tzinfo is None:
            raise ValueError("execution_started_at must be timezone-aware")

        # If external cancellation token provided, use it; otherwise register our own
        if cancellation_token is not None:
            owns_registration = False
        else:
            cancellation_token = await register_call(call_id)
            owns_registration = True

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
            persist_trace_phases=persist_trace_phases,
            request_started_at=request_started_at,
            initial_seq=initial_seq,
            seq_block_end=seq_block_end,
            depth=kwargs.get("depth", 0),
        )
        if persist_trace_phases:
            context.add_custom_metric(DEBUG_CAPTURE_METRIC_KEY, True)

        # Default agent/sub-agent textual output to markdown for UI rendering unless explicitly overridden.
        # Tools already provide an explicit content_type via Tool.run().
        if (
            context.metadata
            and not context.metadata.content_type
            and self.role in (ExecutionType.AGENT, ExecutionType.SUB_AGENT)
        ):
            context.metadata = context.metadata.with_content_type("markdown")
        context.metadata = self._metadata_with_contract_fields(context.metadata)
        from framework.agents.trace_phases import (  # noqa: PLC0415  # LAYER-1: cycle via framework.agents.trace_phases
            queue_trace_phase_persistence,
        )

        execution_setup_phase = None
        execution_start_event = None
        try:
            await ensure_owned_seq_capacity(context)
        except BaseException:
            if owns_registration:
                await deregister_call(call_id)
            raise
        if verbose or parent_call_id is None:
            # Create the lifecycle event before the first yield. A caller can
            # take an observable amount of time to request the next event from
            # this generator, and nested setup owns that interval too.
            execution_start_event = Event.start(
                call_id=call_id,
                name=self.name,
                role=self.role,
                input=input,
                parent_call_id=parent_call_id,
                root_call_id=context.root_call_id,
                metadata=context.metadata,
                seq=context.next_seq(),
            )

        if parent_call_id is not None and (
            self.role == ExecutionType.SUB_AGENT or (self.role == ExecutionType.TOOL and context.persist_trace_phases)
        ):
            from framework.agents.trace_phases import (  # noqa: PLC0415  # LAYER-1: cycle via framework.agents.trace_phases
                TracePhase,
            )

            execution_setup_phase = TracePhase.start(context, "prepare_execution", "Prepare execution")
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

        def close_execution_setup_phase(
            *,
            success: bool = True,
            error_type: str | None = None,
            error_message: str | None = None,
        ) -> Event | None:
            nonlocal execution_setup_phase
            if execution_setup_phase is None:
                return None
            phase = execution_setup_phase
            execution_setup_phase = None
            end_event = phase.end_event(
                context,
                success=success,
                error_type=error_type,
                error_message=error_message,
            )
            queue_trace_phase_persistence(context, end_event)
            return end_event

        try:
            # Emit START for the root execution regardless of verbose so clients can
            # reliably bind stream lifecycle to a call_id. Nested START events remain
            # gated by verbose to avoid exposing tool/sub-agent containers when verbose=False.
            if execution_start_event is not None:
                yield execution_start_event
        except BaseException as exc:
            close_execution_setup_phase(
                success=False,
                error_type=type(exc).__name__,
                error_message=str(exc),
            )
            if owns_registration:
                await deregister_call(call_id)
            raise

        start_time = time.perf_counter()
        success = True
        execution_status = "completed"
        final_result = None
        # Initialized alongside ``final_result`` so cleanup and post-cleanup
        # success emission can read it on every path.
        final_reasoning_result: Any | None = None
        terminal_metrics: ExecutionMetrics | None = None
        terminal_error_type: str | None = None
        terminal_error_message: str | None = None
        terminal_outcome: str | None = None
        terminal_details: dict[str, Any] = {}
        terminal_execution_status: str | None = None
        error_counted = False
        finalization_started_at: datetime | None = None
        finalization_completed_at: datetime | None = None
        finalization_start_seq: int | None = None

        # Function-local imports keep the executable module lightweight during startup.

        trace_span: Any | None = None

        def close_trace_span(succeeded: bool, error_type: str | None = None, error_message: str | None = None) -> None:
            nonlocal trace_span
            if trace_span is None:
                return
            span, trace_span = trace_span, None
            try:
                if error_type:
                    mark_llmobs_span_error(span=span, error_type=error_type, error_message=error_message)
                    span.set_tag("error.msg", redact_text(error_message or ""))
                span.set_tag("success", succeeded)
                span.set_metric("duration_ms", (time.perf_counter() - start_time) * 1000)
            except Exception as exc:  # noqa: BLE001 — tag failures must not prevent span closure
                logger.warning("Execution trace annotation failed", data={"error_type": type(exc).__name__})
            try:
                trace_context.__exit__(None, None, None)
            except Exception as exc:  # noqa: BLE001 — backend teardown must not block terminal events
                logger.warning("Execution trace closure failed", data={"error_type": type(exc).__name__})

        llmobs_handle: LLMObsSpanHandle | None = None
        try:
            request_context = kwargs.get("request_context")
            if request_context is not None and not isinstance(request_context, RuntimeContext):
                raise ValueError("request_context must be a RuntimeContext")
            span_tags = build_llmobs_context_tags(
                context,
                executable_name=self.name,
                executable_role=self.role.value,
                request_context=request_context,
            )

            trace_context = tracing.start_span(
                f"{self.role.value}.execute",
                resource=self.name,
                tags={
                    "call_id": call_id,
                    "parent_call_id": parent_call_id or "",
                    "agent.name": self.name,
                    "agent.role": self.role.value,
                    **span_tags,
                },
            )
            trace_span = trace_context.__enter__()

            if context.parent_call_id is None:
                llmobs_kind = "workflow" if self.role in (ExecutionType.AGENT, ExecutionType.SUB_AGENT) else "tool"
                llmobs_handle = llmobs.start_llmobs_span(
                    llmobs_kind,
                    name=self.name,
                    ml_app=envvars.DD_LLMOBS_ML_APP.get() or envvars.DD_SERVICE.get() or self.name,
                    session_id=context.conversation_id or context.root_call_id or context.call_id,
                    input_data=input,
                    tags=span_tags,
                )
        except BaseException as exc:
            close_execution_setup_phase(
                success=False,
                error_type=type(exc).__name__,
                error_message=str(exc),
            )
            if not isinstance(exc, (OperationCancelled, asyncio.CancelledError, GeneratorExit)):
                mark_llmobs_span_error(
                    span=llmobs_handle.span if llmobs_handle is not None else None,
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                )
            if llmobs_handle is not None:
                llmobs_handle.close()
            close_trace_span(
                False,
                None
                if isinstance(exc, (OperationCancelled, asyncio.CancelledError, GeneratorExit))
                else type(exc).__name__,
                str(exc),
            )
            if owns_registration:
                await deregister_call(call_id)
            raise

        try:
            if execution_setup_phase is not None:
                yield execution_setup_phase.start_event()
        except BaseException as exc:
            close_execution_setup_phase(
                success=False,
                error_type=type(exc).__name__,
                error_message=str(exc),
            )
            if not isinstance(exc, (OperationCancelled, asyncio.CancelledError, GeneratorExit)):
                mark_llmobs_span_error(
                    span=llmobs_handle.span if llmobs_handle is not None else None,
                    error_type=type(exc).__name__,
                    error_message=str(exc),
                )
            if llmobs_handle is not None:
                llmobs_handle.close()
            close_trace_span(
                False,
                None
                if isinstance(exc, (OperationCancelled, asyncio.CancelledError, GeneratorExit))
                else type(exc).__name__,
                str(exc),
            )
            if owns_registration:
                await deregister_call(call_id)
            raise

        try:
            full_result: list[Any] = []
            full_result_segments: list[list[str]] = []
            current_result_segment: list[str] | None = None
            current_result_segment_start = 0
            saw_non_string_result_delta = False
            full_reasoning_result = []

            # ``aclosing`` closes ``_do`` deterministically on every exit path
            # (including the ``OperationCancelled`` raise below): its ``finally``
            # blocks — tool-result persistence, history writes — run immediately
            # instead of waiting for GC to throw ``GeneratorExit`` into the
            # suspended yield, which would kill post-yield persistence
            # nondeterministically.
            async with contextlib.aclosing(self._do(input, context, **kwargs)) as _do_stream:
                while True:
                    await ensure_owned_seq_capacity(context)
                    try:
                        event = await anext(_do_stream)
                    except StopAsyncIteration:
                        break
                    setup_end_event = close_execution_setup_phase()
                    if setup_end_event is not None:
                        yield setup_end_event
                    is_nested_call = event.call_id != call_id
                    is_this_call = not is_nested_call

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

                    if is_this_call:
                        event = self._event_with_contract_metadata(event)

                    is_user_interaction_event = event.type in USER_INTERACTION_EVENT_TYPES
                    content_type = getattr(event.metadata, "content_type", None)
                    event_additional_data = getattr(event.metadata, "additional_data", None) or {}
                    if is_this_call:
                        event_outcome, event_execution_status = terminal_outcome_from_metadata(event_additional_data)
                        if event_outcome is not None:
                            terminal_outcome = event_outcome
                            terminal_execution_status = event_execution_status
                            terminal_details = {
                                key: event_additional_data[key]
                                for key in TERMINAL_DETAIL_KEYS
                                if key in event_additional_data
                            }
                    is_live_stream_delta = is_live_stream_content_type(content_type)
                    is_live_output_event = bool(event_additional_data.get("live_output")) or is_live_stream_delta
                    is_trace_phase_event = event_additional_data.get("trace_phase") is True

                    if (
                        is_trace_phase_event
                        and event.type == EventType.END
                        and event.call_id.startswith(f"{call_id}:phase:")
                    ):
                        queue_trace_phase_persistence(context, event)

                    # Determine if this event should be yielded to the client
                    should_yield = False

                    if is_user_interaction_event:
                        # Approval/question events always emit
                        should_yield = True
                    elif is_nested_call and is_trace_phase_event:
                        # Hidden diagnostic spans power trace waterfalls without
                        # exposing nested lifecycle noise in the visible timeline.
                        should_yield = True
                    elif is_nested_call and is_live_output_event:
                        # Nested live progress/result output is public even when
                        # ordinary nested lifecycle chatter stays verbose-only.
                        should_yield = True
                    elif is_nested_call:
                        # Nested events (tools, sub-agents) only emit when verbose=True
                        should_yield = verbose
                    elif event.type == EventType.DELTA:
                        # This execution's DELTA events: yield immediately if streaming,
                        # otherwise they're aggregated and included in END event
                        should_yield = stream
                    else:
                        # This execution's START/END/ERROR events always emit
                        should_yield = True

                    if should_yield:
                        yield event
                    if is_this_call and event.type == EventType.ERROR:
                        success = False
                        execution_status = "failed"
                        final_result = None
                        self.error_count += 1
                        error_counted = True
                        content = event.content
                        if isinstance(content, dict):
                            terminal_error_type = str(content.get("error_type") or "ExecutionError")
                            terminal_error_message = str(
                                content.get("error_message") or content.get("message") or content
                            )
                        else:
                            terminal_error_type = "ExecutionError"
                            terminal_error_message = str(content) if content is not None else "Execution failed"
                        return

                    # Always aggregate this execution's result deltas for the final
                    # result. Reasoning is a separate output channel: keep it available
                    # for root/direct callers, but never concatenate it into the answer
                    # string or expose it through a sub-agent's tool response.
                    is_tool_called_sub_agent = (
                        self.role == ExecutionType.SUB_AGENT and context.parent_call_id is not None
                    )
                    is_reasoning_delta = is_reasoning_content_type(content_type)
                    if is_this_call and event.type == EventType.DELTA and event.content is not None:
                        if event_additional_data.get("guardrail_block") is True:
                            full_result.clear()
                            full_result_segments.clear()
                            current_result_segment = None
                            saw_non_string_result_delta = False
                        if is_reasoning_delta:
                            if not is_tool_called_sub_agent:
                                full_reasoning_result.append(event.content)
                        elif not is_live_stream_delta:
                            full_result.append(event.content)
                            if isinstance(event.content, str):
                                if current_result_segment is None:
                                    current_result_segment = []
                                    current_result_segment_start = len(full_result) - 1
                                    full_result_segments.append(current_result_segment)
                                current_result_segment.append(event.content)
                            else:
                                saw_non_string_result_delta = True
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
                        current_result_segment = None
                    elif (
                        event_additional_data.get(RESULT_SEGMENT_DISCARD_KEY) == call_id
                        and current_result_segment is not None
                    ):
                        full_result_segments.pop()
                        del full_result[current_result_segment_start:]
                        current_result_segment = None

                setup_end_event = close_execution_setup_phase()
                if setup_end_event is not None:
                    yield setup_end_event

            if full_result_segments and not saw_non_string_result_delta:
                segment_results = [self._aggregate_deltas(segment) for segment in full_result_segments]
                final_result = segment_results[0] if len(segment_results) == 1 else "\n\n".join(segment_results)
            elif full_result:
                final_result = self._aggregate_deltas(full_result)
            final_reasoning_result = self._aggregate_deltas(full_reasoning_result) if full_reasoning_result else None
            if terminal_execution_status is not None:
                execution_status = terminal_execution_status
                if terminal_execution_status != "completed":
                    if terminal_execution_status == "failed" and success and not error_counted:
                        self.error_count += 1
                        error_counted = True
                    success = False

            if success and execution_status == "completed" and context.final_result_override is not None:
                final_result = context.final_result_override

            if success:
                self.success_count += 1

        except OperationCancelled as cancelled:
            success = False
            execution_status = "cancelled"
            final_result = None
            cancel_outcome = cancelled.terminal_outcome
            terminal_error_type = "OperationCancelled"
            terminal_error_message = "Operation cancelled by user request"

            setup_end_event = close_execution_setup_phase(
                success=False,
                error_type=terminal_error_type,
                error_message=terminal_error_message,
            )
            if setup_end_event is not None:
                yield setup_end_event

            close_trace_span(False)

            await self._persist_terminal_marker(
                context,
                content="",
                status="cancelled",
                metadata={"cancelled": True, "terminal_outcome": cancel_outcome},
            )

            yield Event.end(
                call_id=call_id,
                result={
                    "cancelled": True,
                    "status": "cancelled",
                    "terminal_outcome": cancel_outcome,
                },
                parent_call_id=parent_call_id,
                root_call_id=context.root_call_id,
                metadata=(context.metadata or EventMetadata(content_type="json"))
                .with_content_type("json")
                .with_terminal_outcome(cancel_outcome, execution_status="cancelled"),
                seq=context.next_seq(),
            )
            return

        except (DelegationParked, ApprovalDispatchParked, BackgroundTurnDeferred):
            success = False
            execution_status = "waiting"
            # Usage is already recorded per actual provider call. This attempt
            # has no terminal execution metric or END event until it resumes.
            raise

        except asyncio.CancelledError:
            # Preserve cooperative cancellation semantics end-to-end.
            from framework.services.foreground_continuations import (  # noqa: PLC0415  # LAYER-1: cycle via framework.services.foreground_continuations
                preserve_interrupted_foreground_join,
            )

            if await preserve_interrupted_foreground_join(context):
                success = False
                execution_status = "waiting"
                raise
            success = False
            execution_status = "cancelled"
            final_result = None
            terminal_error_type = "CancelledError"
            terminal_error_message = "Execution task was cancelled"
            setup_end_event = close_execution_setup_phase(
                success=False,
                error_type=terminal_error_type,
                error_message=terminal_error_message,
            )
            if setup_end_event is not None:
                yield setup_end_event
            raise

        except GeneratorExit:
            success = False
            execution_status = "cancelled"
            final_result = None
            terminal_error_type = "GeneratorExit"
            terminal_error_message = "Execution stream was closed before completion"
            close_execution_setup_phase(
                success=False,
                error_type=terminal_error_type,
                error_message=terminal_error_message,
            )
            raise

        except Exception as e:  # noqa: BLE001 — top-level execution catch-all; CancelledError handled above
            success = False
            execution_status = "failed"
            final_result = None
            self.error_count += 1
            error_counted = True
            explicit_error_type = getattr(e, "error_type", None)
            explicit_error_message = getattr(e, "error_message", None)
            terminal_error_type = str(explicit_error_type) if explicit_error_type else type(e).__name__
            if explicit_error_message:
                terminal_error_message = str(explicit_error_message)
            elif isinstance(e, FrameworkError):
                # ``str(e)`` for a ToolError prepends "Type(Tool: x): "; the tool
                # identity and type are already structured fields, so surface the
                # raw cause as the message rather than a wrapper prefix.
                terminal_error_message = e.message
            else:
                terminal_error_message = str(e)

            setup_end_event = close_execution_setup_phase(
                success=False,
                error_type=terminal_error_type,
                error_message=terminal_error_message,
            )
            if setup_end_event is not None:
                yield setup_end_event

            close_trace_span(False, terminal_error_type, terminal_error_message)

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
            if (
                self.role in (ExecutionType.TOOL, ExecutionType.SUB_TOOL)
                and base_error_info.get("tool_name") == self.name
            ):
                base_error_info = {**base_error_info, "tool_display_name": self._resolve_display_name(self.label)}
            explicit_retryable = getattr(e, "is_retryable", None)
            if explicit_retryable is None and isinstance(base_error_info.get("retryable"), bool):
                explicit_retryable = base_error_info["retryable"]
            error_classification = classify_agent_chat_error(
                error_type=safe_error_type,
                error_message=safe_error_message,
                exc=e,
                request_id=context.root_call_id or call_id,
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

            await self._persist_terminal_marker(
                context,
                content="**Error**: Agent run failed.",
                status="failed",
                metadata=error_part_extra_metadata(
                    error_type=safe_error_type,
                    error_message=safe_error_message,
                    classification=error_classification,
                    structured_extras=structured_error_info,
                ),
            )

            # Preserve stable keys (error_message/error_type) while adding minimal context
            # for debugging and downstream handling.
            yield Event(
                type=EventType.ERROR,
                call_id=call_id,
                parent_call_id=parent_call_id,
                root_call_id=context.root_call_id,
                content={
                    "error_message": safe_error_message,
                    "error_type": safe_error_type,
                    "error_info": structured_error_info,
                    **error_classification,
                    "executable": {
                        "name": self.name,
                        "role": self.role.value,
                        "class": f"{self.__class__.__module__}.{self.__class__.__name__}",
                    },
                },
                metadata=(context.metadata or EventMetadata(content_type="json")).with_content_type("json"),
                seq=context.next_seq(),
            )
            return

        finally:
            finalization_started_at = datetime.now(timezone.utc)
            if conversation_history is not None and context.conversation_history is not conversation_history:
                conversation_history[:] = context.conversation_history
            finalization_start_seq = context.seq_counter

            trace_phase_tasks = context.trace_phase_persistence_tasks
            context.trace_phase_persistence_tasks = []
            if trace_phase_tasks:
                # Keep writes off the hot path, but finish them before the terminal
                # event so timeline rehydration sees the complete waterfall.
                await asyncio.gather(*trace_phase_tasks, return_exceptions=True)

            # Only deregister if we registered (not using parent's token)
            if owns_registration:
                await deregister_call(call_id)

            duration = time.perf_counter() - start_time
            self.request_count += 1
            self.total_duration += duration

            if llmobs_handle is not None:
                llmobs_status = (
                    "waiting"
                    if execution_status == "waiting"
                    else "success"
                    if success
                    else "cancelled"
                    if execution_status == "cancelled"
                    else "error"
                )
                safe_terminal_error_type = (
                    redact_text(terminal_error_type, max_chars=256)
                    if execution_status == "failed" and terminal_error_type
                    else None
                )
                safe_terminal_error_message = (
                    redact_text(terminal_error_message)
                    if execution_status == "failed" and terminal_error_message
                    else None
                )
                llmobs_output = (
                    final_result
                    if success
                    else {
                        "status": llmobs_status,
                        "error_type": safe_terminal_error_type,
                        "error_message": safe_terminal_error_message,
                        "result": final_result,
                    }
                )
                if execution_status == "failed":
                    mark_llmobs_span_error(
                        span=llmobs_handle.span,
                        error_type=terminal_error_type,
                        error_message=terminal_error_message,
                    )
                with contextlib.suppress(Exception):
                    llmobs.annotate_llmobs_span(
                        span=llmobs_handle.span,
                        output_data=llmobs_output,
                        metrics={"duration_ms": duration * 1000},
                        tags={**span_tags, "status": llmobs_status},
                    )
                with contextlib.suppress(Exception):
                    llmobs_handle.close()

            close_trace_span(
                success, terminal_error_type if execution_status == "failed" else None, terminal_error_message
            )

            try:
                _obs_metrics = MetricsClient.get()
                _obs_tags = [
                    f"name:{self.name}",
                    f"role:{self.role.value}",
                    f"success:{str(success).lower()}",
                    f"status:{execution_status}",
                ]
                _obs_metrics.histogram("execution.duration_seconds", duration, tags=_obs_tags)
                _obs_metrics.increment("execution.count", tags=_obs_tags)
                if execution_status == "failed":
                    _obs_metrics.increment("execution.errors", tags=_obs_tags)
            except (ValueError, TypeError, RuntimeError):
                pass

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
                if self.enable_metrics and execution_status != "waiting":
                    fire_and_forget(
                        finalize_metrics(
                            success=success,
                            error_type=(
                                redact_text(terminal_error_type or "ExecutionError", max_chars=256)
                                if execution_status == "failed"
                                else None
                            ),
                            error_message=(
                                redact_text(terminal_error_message)
                                if execution_status == "failed" and terminal_error_message
                                else None
                            ),
                        ),
                        description="agent final execution metrics",
                    )
            elif (
                self.enable_metrics
                and not success
                and self.role == ExecutionType.AGENT
                and parent_call_id is None
                and context.conversation_id
            ):
                # Agent._do publishes its richer finalizer only after run
                # preparation succeeds. Failures before that point (for
                # example an unavailable LLM service, invalid selected tools,
                # or a prompt guardrail rejection) still need one terminal
                # execution_metrics row. Keep this fallback here, where the
                # terminal outcome is known, and only use it when the body did
                # not publish a finalizer so normal runs cannot double-write.
                from framework.services.execution_service import (  # noqa: PLC0415  # LAYER-1: cycle via framework.services.execution_service
                    ExecutionService,
                )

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
                fire_and_forget(
                    ExecutionService.log_execution_metrics(
                        call_id=call_id,
                        conversation_id=context.conversation_id,
                        execution_type=ExecutionType.AGENT,
                        metrics=ExecutionMetrics(
                            duration=duration,
                            success=False,
                            error_type=(
                                redact_text(terminal_error_type or "ExecutionError", max_chars=256)
                                if execution_status == "failed"
                                else None
                            ),
                            error_message=(
                                redact_text(terminal_error_message)
                                if execution_status == "failed" and terminal_error_message
                                else None
                            ),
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

            if success:
                if self.enable_metrics:
                    llm_metrics = context.get_llm_metrics()
                    terminal_metrics = ExecutionMetrics(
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
                else:
                    terminal_metrics = None

            finalization_completed_at = datetime.now(timezone.utc)

        if success or terminal_outcome is not None:
            if (
                success
                and finalization_started_at is not None
                and finalization_completed_at is not None
                and (self.role in (ExecutionType.AGENT, ExecutionType.SUB_AGENT) or context.persist_trace_phases)
            ):
                from framework.agents.trace_phases import (  # noqa: PLC0415  # LAYER-1: cycle via framework.agents.trace_phases
                    TracePhase,
                    completed_phase_events,
                    persist_trace_phase_completion,
                )

                # No ``parent_call_id`` override: this phase measures the ``finally``
                # block above, which runs after ``aclosing(self._do(...))`` has closed
                # the body generator. Every phase opened inside ``_do`` is therefore
                # already ended, and the executable call itself is what contains this
                # work — so ``context.call_id`` is the true parent, not a fallback.
                for trace_event in completed_phase_events(
                    context,
                    name="finalize_execution",
                    label="Finalize execution",
                    started_at=finalization_started_at,
                    ended_at=finalization_completed_at,
                    start_seq=finalization_start_seq,
                    result={"success": success},
                ):
                    trace_phase_task = queue_trace_phase_persistence(context, trace_event)
                    if trace_phase_task is not None:
                        trace_persistence_phase = TracePhase.start(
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
                            error_message=str(persistence_error)
                            if isinstance(persistence_error, BaseException)
                            else None,
                        )
                        await asyncio.gather(
                            persist_trace_phase_completion(context, trace_persistence_end),
                            return_exceptions=True,
                        )
                        yield trace_persistence_end
                    yield trace_event

            end_metadata = context.metadata
            if terminal_outcome is not None:
                terminal_end_status = terminal_execution_status or execution_status_for_terminal_outcome(
                    terminal_outcome
                )
                end_metadata = (end_metadata or EventMetadata(content_type="json")).with_terminal_outcome(
                    terminal_outcome,
                    execution_status=terminal_end_status,
                )
            if terminal_details:
                end_metadata.additional_data.update(terminal_details)
            await ensure_owned_seq_capacity(context)
            end_event = Event.end(
                call_id=call_id,
                result=final_result,
                metrics=terminal_metrics,
                parent_call_id=parent_call_id,
                root_call_id=context.root_call_id,
                metadata=end_metadata,
                seq=context.next_seq(),
            )
            if final_reasoning_result is not None and isinstance(end_event.content, dict):
                end_event.content["reasoning_summary"] = final_reasoning_result
            yield end_event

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
            or self.role != ExecutionType.AGENT
            or context.parent_call_id is not None
            or _has_durable_assistant_message_state(context)
        ):
            return
        from framework.services.outbox_handlers import (  # noqa: PLC0415  # LAYER-1: cycle via framework.services.outbox_handlers
            HANDLER_RECORD_AGENT_TEXT_SEGMENT,
        )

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
    async def _do(self, input: str, context: ExecutionContext, **kwargs) -> AsyncIterator[Event]:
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


__all__ = [
    "EventType",
    "EventMetadata",
    "ExecutionContext",
    "ExecutionMetrics",
    "Event",
    "Executable",
    "RESULT_SEGMENT_BOUNDARY_KEY",
    "RESULT_SEGMENT_DISCARD_KEY",
]
