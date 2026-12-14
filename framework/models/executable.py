"""Execution contexts, metrics, sequence ownership and progress events."""

import asyncio
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from framework import conversation_part_store
from framework.context.saved_agent_definition import SavedAgentDefinition
from framework.context_usage import PRIVATE_CONTEXT_USAGE_METRIC_KEYS
from framework.exceptions import FrameworkError
from framework.execution_contract import (
    ExecutionType,
)
from framework.models.events import (
    RESULT_SEGMENT_BOUNDARY_KEY,
    RESULT_SEGMENT_DISCARD_KEY,
    Event,
    EventMetadata,
    EventType,
    HistoryRewrite,
)
from framework.plugins.budget_context import BudgetContext
from framework.utils.decimal_format import canonical_decimal

if TYPE_CHECKING:
    from framework.citations.egress import CitationInvocation
    from framework.models.recorded_tool_call import RecordedToolCall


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
    # The observed result a recorded Lab lane replays for this tool call instead of running it.
    recorded_tool_call: "RecordedToolCall | None" = field(default=None, repr=False, kw_only=True)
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
    def resolved_root_call_id(self) -> str:
        """``root_call_id`` as ``__post_init__`` defaults it: this execution's own ``call_id`` at the root."""
        return self.root_call_id if self.root_call_id is not None else self.call_id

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

    block_size = conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE
    start = await conversation_part_store.reserve_conversation_part_seq_block(conversation_id, block_size=block_size)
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

    if not context.conversation_id:
        raise ValueError("adopt_owned_seq_block requires a conversation_id")
    if type(child_block_size) is not int or child_block_size < 0:
        raise ValueError("child_block_size must be a non-negative integer")
    block_size = conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE
    reservation_start = await conversation_part_store.reserve_conversation_part_seq_block(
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

    reserve = max(1, conversation_part_store.DEFAULT_SEQ_BLOCK_SIZE // 2)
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


__all__ = [
    "EventType",
    "EventMetadata",
    "ExecutionContext",
    "ExecutionMetrics",
    "Event",
    "RESULT_SEGMENT_BOUNDARY_KEY",
    "RESULT_SEGMENT_DISCARD_KEY",
]
