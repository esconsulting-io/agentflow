"""Shared data models for the agent module."""

import asyncio
from collections.abc import Mapping
import dataclasses
from datetime import datetime
import enum
from typing import TYPE_CHECKING, Any

from agentflow_core.guardrails.execution import GuardrailExecutionPlan
from agentflow_core.models.call_overrides import LLMCallOverrides
from agentflow_core.models.turn_budget import _TURN_CHECKPOINT_STATE_FIELDS, TurnBudget, parse_turn_budget_checkpoint

if TYPE_CHECKING:
    from agentflow_core.agents.tool_executor import ToolExecutor
    from agentflow_core.citations.egress import CitationInvocation
    from agentflow_core.database.base import ArtifactData
    from agentflow_core.execution.runtime_context import RuntimeContext
    from agentflow_core.execution.trace_phases import TracePhase
    from agentflow_core.llm.tenant_resolution import ResolvedTenantModel
    from agentflow_core.models.executable import Event
    from agentflow_core.observability.llmobs import LLMObsSpanHandle


@dataclasses.dataclass
class ChatTurnResult:
    """Result from a single chat turn (LLM call + streaming)."""

    content: str
    tool_calls: list[dict[str, Any]]
    reasoning: str
    content_start_seq: int
    reasoning_start_seq: int | None
    finish_reason: str | None = None
    content_started_at: datetime | None = None
    content_completed_at: datetime | None = None
    reasoning_started_at: datetime | None = None
    reasoning_completed_at: datetime | None = None
    durable_text_part_id: str | None = None
    citation_invocation: "CitationInvocation | None" = dataclasses.field(default=None, repr=False, compare=False)
    # Public JSON projection, populated only by the existing final schema gate.
    canonical_structured_response: str | None = None
    # Provider-native replay sequence (signed thinking or OpenRouter reasoning details).
    # None means absent; [] can be an explicit provider state required on continuation.
    # The producing model's provenance fences reuse; display text is not a substitute.
    thinking_blocks: list[dict[str, Any]] | None = None
    # OpenAI encrypted reasoning payload for this turn
    # (``ResponseMetadata["reasoning_items"]``): replayed next to the turn's
    # function_call items when a non-chained Responses request rebuilds the
    # in-flight tool loop. Persisted on the turn's first tool_request row.
    reasoning_items: dict[str, Any] | None = None
    # The model, provider account and tool set this turn's reasoning artifacts
    # are bound to (``ResponseMetadata["_reasoning_provenance"]``).
    reasoning_provenance: dict[str, Any] | None = None
    streamed_artifact_ids: list[str] = dataclasses.field(default_factory=list)
    artifact_publications: tuple["ArtifactData", ...] = ()
    # Compact provider/adapter counters retained when a turn has no visible
    # content or tool calls. Full prompt/tool payloads stay in opt-in request
    # snapshots; these counters make empty-response failures diagnosable from
    # the normal agent trace.
    stream_diagnostics: dict[str, Any] | None = None
    turn_completion_phase: "TracePhase | None" = None
    # Validation result for an artifact or tag this turn authored and the server rejected. The turn's
    # response is withdrawn and this text is the persisted conversation message that follows it.
    generation_feedback: str | None = None


@dataclasses.dataclass
class ChatTurnPayload:
    """Terminal payload yielded by ``Agent.chat()`` after the LLM stream ends.

    ``chat()`` yields ``(event, None)`` for each streamed delta and a single
    final ``(None, ChatTurnPayload)``. Carrying the turn's accumulated state in
    a typed object — instead of a dict-shaped sentinel ``Event`` on the same
    delta channel — keeps the terminal signal off any client-bound stream.
    """

    final_response: str
    tool_calls: list[dict[str, Any]]
    reasoning_summary: str | None
    thinking_blocks: list[dict[str, Any]] | None
    reasoning_items: dict[str, Any] | None
    reasoning_provenance: dict[str, Any] | None = None
    finish_reason: str | None = None
    streamed_artifact_ids: list[str] = dataclasses.field(default_factory=list)
    artifact_publications: tuple["ArtifactData", ...] = ()
    stream_diagnostics: dict[str, Any] | None = None
    turn_completion_phase: "TracePhase | None" = None
    generation_feedback: str | None = None
    rejected_output: str | None = None


@dataclasses.dataclass
class TurnState:
    """Mutable state for the agent conversation loop in ``_do()``."""

    turn: int = 0
    completed: bool = False
    response_guardrail_attempts: int = 0
    # Response-format corrections granted this run.
    generation_repair_attempts: int = 0
    # Transient empty-LLM-response retries. Tracked separately from ``turn``
    # so a model that returns nothing (no content, no tool calls) does not
    # burn the user's ``max_turns`` budget for zero progress. Reset to 0 on
    # any turn that produces output (content or tool calls), so the cap bounds
    # consecutive empty blips rather than accumulating run-wide.
    empty_response_retries: int = 0
    # Transient provider stream failures that happen before client-visible
    # assistant text escaped. Refunded like empty responses because the failed
    # turn made no user-visible progress.
    turn_stream_retries: int = 0
    turn_stream_started_at: float | None = None
    turn_stream_retry_started_at: float | None = None
    # A reply that presents an artifact the run cannot resolve gets one repair
    # turn with the contract error as feedback; a second violation fails the run.
    artifact_contract_repaired: bool = False
    continue_after_parent_message_reply: bool = False
    completed_assistant_turn: ChatTurnResult | None = None
    forced_final_attempts: int = 0
    forced_final_attempt_limit: int = 0
    forced_final_empty_retries: int = 0
    forced_final_guardrail_retries: int = 0

    def refund_unproductive_turn(self) -> None:
        self.turn = max(self.turn - 1, 0)

    @property
    def generation_repairs_remaining(self) -> int:
        return max(2 - self.generation_repair_attempts, 0)

    def grant_generation_repair(self) -> bool:
        if not self.generation_repairs_remaining:
            return False
        self.generation_repair_attempts += 1
        return True


class TurnOutcome(enum.Enum):
    """Result of one ``_run_turn`` invocation, read by ``_run_turn_loop`` to
    decide whether to iterate again, exit successfully, or exit with error.

    The "why" of a ``FAIL`` lives on the ``Event.error`` the turn emitted
    alongside the outcome — keeping the outcome generic lets new fatal
    paths slot in without renaming.
    """

    CONTINUE = "continue"  # loop again (tool dispatch, guardrail rewrite, empty-retry, etc.)
    COMPLETED = "completed"  # final assistant text persisted; exit loop successfully
    FAIL = "fail"  # graceful error exit; turn already emitted Event.error


@dataclasses.dataclass
class RuntimeContextInvariants:
    """Per-``_do()`` memo of the runtime-context injection inputs that derive
    purely from ``request_context``.

    Prompt-bearing context is prepared once in ``_prepare_run``; run-owned
    diagnostics may still accumulate. The injected prefixes, reminders and
    context blocks are invariant for the run and resolved once here. The
    injection target (latest user message) is not memoized because
    compaction/recovery can replace history between turns.
    """

    persisted_context_blocks: list[str] = dataclasses.field(default_factory=list)
    reminders: list[str] = dataclasses.field(default_factory=list)
    prefixes: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass
class _RunState:
    """Aggregate state assembled by ``Agent._prepare_run`` and consumed by
    ``_run_turn_loop`` / ``_run_forced_final_turn``.

    Bundling these into one record keeps the turn-loop signature small —
    a reader sees one value flowing through the per-turn lifecycle
    instead of ten parameters.
    """

    request_context: "RuntimeContext"
    executor: "ToolExecutor"
    params: LLMCallOverrides
    system_messages: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    injection_invariants: "RuntimeContextInvariants"
    max_turns: dataclasses.InitVar[int]
    turn_state: TurnState
    llmobs_handle: "LLMObsSpanHandle | None"
    execution_start: float
    guardrail_execution_plan: GuardrailExecutionPlan = dataclasses.field(default_factory=GuardrailExecutionPlan)
    guardrail_run_id: str | None = None
    max_response_guardrail_retries: dataclasses.InitVar[int] = 2
    trace_events: list["Event"] = dataclasses.field(default_factory=list)
    context_usage_snapshot_tasks: list[asyncio.Task[Any]] = dataclasses.field(default_factory=list)
    resolved_tenant_model: "ResolvedTenantModel | None" = None
    allowed_artifact_types: frozenset[str] = frozenset()
    skip_initial_pending_injection_check: bool = False
    # True only for an in-process (blocking) sub-agent run. A blocking child can
    # never receive a parent→child injection: the comms channel
    # (``message_sub_agent``) targets background ``sub_agent_async`` jobs, and the
    # parent is itself suspended awaiting the child. So the per-turn pending
    # injection SELECT is pure latency and ``_run_turn`` skips it entirely.
    is_blocking_sub_agent: bool = False
    # Seq of the persisted root user-message part that started this run. The
    # per-turn root delivery rail treats any ``artifact_action`` system event
    # with a greater seq as external input that landed mid-turn and must reach
    # the running agent. ``None`` when this run has no root user-message seq.
    root_user_message_seq: int | None = None
    # Injected parts a reclaimed background invocation already rebuilt from its
    # persisted scope, so the turn-top injection check does not append them again.
    initial_input_part_ids: frozenset[str] = frozenset()
    # The final answer a reclaimed invocation had already persisted as its last turn.
    resumed_final_answer: str | None = None
    turn_budget: TurnBudget = dataclasses.field(init=False)

    def __post_init__(self, max_turns: int, max_response_guardrail_retries: int) -> None:
        self.turn_budget = TurnBudget(
            base_max_turns=max_turns,
            response_guardrail_extension_limit=max_response_guardrail_retries,
        )

    def capture_turn_budget_checkpoint(self) -> dict[str, int | bool]:
        """Actual consumed/current rounds and bounded policy counters, never transcript-derived."""
        return {
            "version": 5,
            **self.turn_budget.to_audit_dict(turn=self.turn_state.turn),
            **{name: getattr(self.turn_state, name) for name in _TURN_CHECKPOINT_STATE_FIELDS},
            # Version 5 carries this retired field so workers that read only versions 1-5 can resume it.
            "turn_budget_warning_injected": False,
        }

    def restore_turn_budget_checkpoint(self, checkpoint: Mapping[str, int | bool]) -> None:
        budget, state = parse_turn_budget_checkpoint(checkpoint)
        self.turn_budget = budget
        for name, value in state.items():
            setattr(self.turn_state, name, value)
