"""Shared data models for the agent module."""

import asyncio
from collections.abc import Mapping
import dataclasses
from datetime import datetime
import enum
from typing import TYPE_CHECKING, Any, Literal, cast

from framework.artifacts.generation_errors import ArtifactRepairMode
from framework.guardrails.execution import GuardrailExecutionPlan
from framework.llm.model_registry import ReasoningConfig

if TYPE_CHECKING:
    from framework.agents.response_chain import ResponseChainManager
    from framework.agents.tool_executor import ToolExecutor
    from framework.agents.trace_phases import TracePhase
    from framework.batch.completion_review_runtime import CompletionReviewRuntime
    from framework.citations.egress import CitationInvocation
    from framework.execution.runtime_context import RuntimeContext
    from framework.models.executable import Event
    from framework.observability.llmobs import LLMObsSpanHandle
    from framework.services.tenant_llm_service import ResolvedTenantModel


# Bounds completion-boundary rechecks for external input that lands after the
# turn's top-of-loop input poll.
_COMPLETION_CONTINUATION_RECHECK_LIMIT = 3
CompletionMode = Literal["automatic", "parent_review"]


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
    # Provider-native reasoning blocks (Anthropic extended thinking). Each
    # block carries a signature required for round-trip on continuation
    # turns with tool_use; passing the plain ``reasoning`` text alone loses
    # the signature and silently downgrades extended thinking on turn 2+.
    thinking_blocks: list[dict[str, Any]] | None = None
    # OpenAI encrypted reasoning payload for this turn
    # (``ResponseMetadata["reasoning_items"]``): replayed next to the turn's
    # function_call items when a non-chained Responses request rebuilds the
    # in-flight tool loop. Persisted on the turn's first tool_request row.
    reasoning_items: dict[str, Any] | None = None
    # Artifact rows the ArtifactMiddleware persisted while streaming this
    # turn. A reflection-rejected draft never reaches the user, so the
    # reject path drives these rows terminal — without this they would
    # survive as records for content the user never saw.
    streamed_artifact_ids: list[str] = dataclasses.field(default_factory=list)
    # Compact provider/adapter counters retained when a turn has no visible
    # content or tool calls. Full prompt/tool payloads stay in opt-in request
    # snapshots; these counters make empty-response failures diagnosable from
    # the normal agent trace.
    stream_diagnostics: dict[str, Any] | None = None
    turn_completion_phase: "TracePhase | None" = None
    generation_feedback: str | None = None
    generation_repair_mode: ArtifactRepairMode = ArtifactRepairMode.PRIVATE
    # User-facing explanation the turn ends with when its repairs run out (set for rejected view tags).
    generation_failure_explanation: str | None = None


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
    finish_reason: str | None = None
    streamed_artifact_ids: list[str] = dataclasses.field(default_factory=list)
    stream_diagnostics: dict[str, Any] | None = None
    turn_completion_phase: "TracePhase | None" = None
    generation_feedback: str | None = None
    generation_repair_mode: ArtifactRepairMode = ArtifactRepairMode.PRIVATE
    generation_failure_explanation: str | None = None


@dataclasses.dataclass
class TurnBudget:
    """Owns the mutable turn cap for one agent run.

    ``base_max_turns`` is the caller/config contract. Extensions are named and
    bounded here so the loop has one place to answer "how many turns remain?"
    and one audit payload for why the effective cap moved.
    """

    base_max_turns: int
    reflection_extension_limit: int = 0
    response_guardrail_extension_limit: int = 0
    completion_continuation_recheck_limit: int = _COMPLETION_CONTINUATION_RECHECK_LIMIT
    reflection_extensions_granted: int = 0
    response_guardrail_extensions_granted: int = 0
    completion_continuation_rechecks: int = 0
    completion_continuation_extensions_granted: int = 0
    parent_reply_extensions_granted: int = 0

    @property
    def enabled(self) -> bool:
        return self.base_max_turns > 0

    @property
    def effective_max_turns(self) -> int:
        return (
            self.base_max_turns
            + self.reflection_extensions_granted
            + self.response_guardrail_extensions_granted
            + self.completion_continuation_extensions_granted
            + self.parent_reply_extensions_granted
        )

    @property
    def parent_reply_extension_limit(self) -> int:
        if not self.enabled:
            return 0
        return max(self.base_max_turns // 2, 1)

    def remaining_turns(self, turn: int) -> int:
        return max(self.effective_max_turns - turn, 0)

    def has_turn_available(self, turn: int) -> bool:
        return self.remaining_turns(turn) > 0

    def is_exhausted(self, turn: int) -> bool:
        return self.enabled and turn >= self.effective_max_turns

    def grant_reflection_extension(self) -> bool:
        if not self.enabled or self.reflection_extensions_granted >= self.reflection_extension_limit:
            return False
        self.reflection_extensions_granted += 1
        return True

    def grant_response_guardrail_extension(self) -> bool:
        if not self.enabled or self.response_guardrail_extensions_granted >= self.response_guardrail_extension_limit:
            return False
        self.response_guardrail_extensions_granted += 1
        return True

    def can_recheck_completion_continuation(self) -> bool:
        return self.completion_continuation_rechecks < self.completion_continuation_recheck_limit

    def record_completion_continuation_recheck(self, turn: int) -> None:
        self.completion_continuation_rechecks += 1
        if self.is_exhausted(turn):
            self.completion_continuation_extensions_granted += 1

    def grant_parent_reply_extension(self, turn: int) -> bool:
        if not self.is_exhausted(turn) or self.parent_reply_extensions_granted >= self.parent_reply_extension_limit:
            return False
        self.parent_reply_extensions_granted += 1
        return True

    def to_audit_dict(self, *, turn: int) -> dict[str, int]:
        return {
            "base_max_turns": self.base_max_turns,
            "effective_max_turns": self.effective_max_turns,
            "remaining_turns": self.remaining_turns(turn),
            "reflection_extensions_granted": self.reflection_extensions_granted,
            "reflection_extension_limit": self.reflection_extension_limit,
            "response_guardrail_extensions_granted": self.response_guardrail_extensions_granted,
            "response_guardrail_extension_limit": self.response_guardrail_extension_limit,
            "completion_continuation_rechecks": self.completion_continuation_rechecks,
            "completion_continuation_recheck_limit": self.completion_continuation_recheck_limit,
            "completion_continuation_extensions_granted": self.completion_continuation_extensions_granted,
            "parent_reply_extensions_granted": self.parent_reply_extensions_granted,
            "parent_reply_extension_limit": self.parent_reply_extension_limit,
        }


@dataclasses.dataclass
class TurnState:
    """Mutable state for the agent conversation loop in ``_do()``."""

    turn: int = 0
    completed: bool = False
    reflection_attempts: int = 0
    response_guardrail_attempts: int = 0
    generation_repair_attempts: int = 0
    generated_artifact_repair_pending: bool = False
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
    total_turn_stream_retries: int = 0
    # A reply that presents an artifact the run cannot resolve gets one repair
    # turn with the contract error as feedback; a second violation fails the run.
    artifact_contract_repaired: bool = False
    continue_after_parent_message_reply: bool = False
    # Last non-empty assistant text the agent streamed to the user this run
    # (pre-tool preamble before a tool call). Used as the forced-final
    # fallback so a long, productive run that ends on an empty wrap-up turn
    # still delivers the agent's last substantive answer instead of a bare
    # ``MaxTurnsExhaustedError``.
    last_assistant_content: str = ""
    completed_assistant_turn: ChatTurnResult | None = None
    last_assistant_citations: "CitationInvocation | None" = dataclasses.field(default=None, repr=False, compare=False)
    # Durable ``conversation_parts`` part id that ``last_assistant_content``
    # was already persisted under (the streaming row id for a root agent).
    # The forced-final fallback reuses it as the persistence idempotency
    # key so surfacing the already-streamed answer checkpoints that row
    # instead of writing a duplicate ``agent_text`` row.
    last_assistant_part_id: str | None = None
    last_assistant_finish_reason: str | None = None
    # False when reflection buffered and suppressed the pre-tool text from the
    # client stream. The forced-final fallback must emit it before persisting.
    last_assistant_content_streamed: bool = True
    turn_budget_warning_injected: bool = False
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

    CONTINUE = "continue"  # loop again (tool dispatch, reflection refine, empty-retry, etc.)
    COMPLETED = "completed"  # final assistant text persisted; exit loop successfully
    FAIL = "fail"  # graceful error exit; turn already emitted Event.error


@dataclasses.dataclass
class RuntimeContextInvariants:
    """Per-``_do()`` memo of the runtime-context injection inputs that derive
    purely from ``request_context``.

    ``request_context`` is built once in ``_prepare_run`` and never mutated
    mid-run, so the injected prefixes, reminders, and context
    blocks are invariant for the whole run and are resolved once here. The
    injection target (latest user message) is not memoized because
    compaction/recovery can replace history between turns.
    """

    persisted_context_blocks: list[str] = dataclasses.field(default_factory=list)
    reminders: list[str] = dataclasses.field(default_factory=list)
    prefixes: list[str] = dataclasses.field(default_factory=list)


@dataclasses.dataclass(frozen=True)
class LLMCallOverrides:
    """The LLM tuning knobs for one agent run, resolved once in
    ``Agent._prepare_run`` and threaded as a single value through the chat
    turn loop, tool dispatch, and the executor's per-turn snapshot.

    Frozen so a per-turn variant (the post-first-turn ``tool_choice`` reset and
    the forced-final ``tool_choice="none"`` override) is produced with
    ``dataclasses.replace`` rather than mutating the shared run-wide value.
    """

    model: str | None = None
    temperature: float | None = None
    max_tokens: int | None = None
    top_p: float | None = None
    frequency_penalty: float | None = None
    presence_penalty: float | None = None
    verbosity: str | None = None
    reasoning: ReasoningConfig | None = None
    # OpenRouter-only: controls OpenRouter's ``reasoning.exclude`` response-visibility
    # flag. Supplying it for any other provider's model is rejected at dispatch.
    include_reasoning: bool | None = None
    reasoning_summary: str | None = None
    show_reasoning: bool | None = None
    tool_choice: str | dict[str, Any] | None = None
    response_format: dict[str, Any] | None = None


@dataclasses.dataclass(frozen=True)
class SubAgentToolOverrides:
    """Validated controls explicitly supplied in one sub-agent tool payload.

    ``supplied_fields`` preserves the distinction between an omitted control
    and an explicit null. Approval may change a control to null and must be
    able to clear the value resolved before approval; omitted fields retain
    the original dispatch fallback.
    """

    supplied_fields: frozenset[str]
    model: str | None = None
    temperature: float | None = None
    reasoning: ReasoningConfig | None = None
    # OpenRouter-only: controls OpenRouter's ``reasoning.exclude`` response-visibility
    # flag. Supplying it for any other provider's model is rejected at dispatch.
    include_reasoning: bool | None = None
    blocking: bool | None = None
    completion_mode: CompletionMode = "automatic"
    voice: str | None = None
    style: str | None = None
    verbosity: str | None = None


def resolve_sub_agent_tool_overrides(
    tool_args: dict[str, Any],
    active_control_fields: frozenset[str] | set[str],
) -> SubAgentToolOverrides:
    """Resolve one sub-agent payload's active controls exactly once."""

    supplied_fields = frozenset(tool_args).intersection(active_control_fields)
    reasoning = tool_args.get("reasoning") if "reasoning" in supplied_fields else None
    if reasoning is not None and not isinstance(reasoning, ReasoningConfig):
        reasoning = ReasoningConfig.model_validate(reasoning)
    completion_mode = (
        tool_args.get("completion_mode", "automatic") if "completion_mode" in active_control_fields else "automatic"
    )
    blocking = tool_args.get("blocking", True) if "blocking" in active_control_fields else True
    validate_sub_agent_completion_mode(completion_mode, blocking=blocking)

    return SubAgentToolOverrides(
        supplied_fields=supplied_fields,
        model=tool_args.get("model") if "model" in supplied_fields else None,
        temperature=tool_args.get("temperature") if "temperature" in supplied_fields else None,
        reasoning=reasoning,
        include_reasoning=tool_args.get("include_reasoning") if "include_reasoning" in supplied_fields else None,
        blocking=tool_args.get("blocking") if "blocking" in supplied_fields else None,
        completion_mode=completion_mode,
        voice=tool_args.get("voice") if "voice" in supplied_fields else None,
        style=tool_args.get("style") if "style" in supplied_fields else None,
        verbosity=tool_args.get("verbosity") if "verbosity" in supplied_fields else None,
    )


def validate_sub_agent_completion_mode(completion_mode: CompletionMode, *, blocking: bool) -> None:
    if completion_mode not in ("automatic", "parent_review"):
        raise ValueError("completion_mode must be 'automatic' or 'parent_review'")
    if completion_mode == "parent_review" and blocking:
        raise ValueError("completion_mode='parent_review' requires blocking=False")


@dataclasses.dataclass
class _PlanStalenessTracker:
    """Tracks plan-tool cadence for the server-side staleness nudge.

    A plan whose steps sit ``in_progress``/``pending`` while the agent keeps
    calling OTHER tools is a stale plan: progress discipline is prompt-only
    (tool_guidance rule 9) and decays over long sessions. The turn loop counts
    non-plan tool iterations since the last ``planning``/``update_plan`` call and
    nudges once per stale stretch. All flags reset when a plan tool runs, so a
    plan that goes stale AGAIN after an update can be nudged again.
    """

    # Consecutive tool iterations that called other tools but no plan tool.
    iterations_since_plan_tool: int = 0
    # The top-of-turn stretch has already been evaluated (nudge fired or the
    # plan had nothing actionable). Suppresses re-querying every turn.
    stale_checked_since_plan_tool: bool = False
    # The completion seam has already been evaluated this stretch. One nudge,
    # then complete regardless — no completion loop.
    completion_checked_since_plan_tool: bool = False
    # Sticky: any tool (plan or otherwise) ran at some point this run. Gates the
    # completion-seam plan read so a pure-chat turn issues no query at all.
    tool_activity_seen: bool = False

    def record_tool_batch(self, *, ran_plan_tool: bool, ran_other_tool: bool) -> None:
        if ran_plan_tool or ran_other_tool:
            self.tool_activity_seen = True
        if ran_plan_tool:
            self.iterations_since_plan_tool = 0
            self.stale_checked_since_plan_tool = False
            self.completion_checked_since_plan_tool = False
        elif ran_other_tool:
            self.iterations_since_plan_tool += 1


_TURN_CHECKPOINT_STATE_FIELDS = {
    "turn": int,
    "reflection_attempts": int,
    "response_guardrail_attempts": int,
    "generation_repair_attempts": int,
    "generated_artifact_repair_pending": bool,
    "empty_response_retries": int,
    "turn_stream_retries": int,
    "total_turn_stream_retries": int,
    "artifact_contract_repaired": bool,
    "continue_after_parent_message_reply": bool,
    "turn_budget_warning_injected": bool,
    "forced_final_attempts": int,
    "forced_final_attempt_limit": int,
    "forced_final_empty_retries": int,
    "forced_final_guardrail_retries": int,
}


@dataclasses.dataclass
class _RunState:
    """Aggregate state assembled by ``Agent._prepare_run`` and consumed by
    ``_run_turn_loop`` / ``_run_forced_final_turn``.

    Bundling these into one record keeps the turn-loop signature small —
    a reader sees one value flowing through the per-turn lifecycle
    instead of ten parameters.
    """

    request_context: "RuntimeContext"
    response_chain: "ResponseChainManager"
    executor: "ToolExecutor"
    params: LLMCallOverrides
    system_messages: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    injection_invariants: "RuntimeContextInvariants"
    max_turns: dataclasses.InitVar[int]
    max_reflection_attempts: int
    effective_reflection: bool
    # Raw user input for this turn: a plain string on text-only turns, or a
    # multimodal content-part list on vision turns. Reflection consumes this
    # so it can judge the answer against the original images.
    original_user_content: str | list[dict[str, Any]]
    reflection_history: list[dict[str, Any]]
    turn_state: TurnState
    llmobs_handle: "LLMObsSpanHandle | None"
    execution_start: float
    completion_review: "CompletionReviewRuntime | None" = None
    guardrail_execution_plan: GuardrailExecutionPlan = dataclasses.field(default_factory=GuardrailExecutionPlan)
    guardrail_run_id: str | None = None
    max_response_guardrail_retries: int = 2
    trace_events: list["Event"] = dataclasses.field(default_factory=list)
    context_usage_snapshot_tasks: list[asyncio.Task[Any]] = dataclasses.field(default_factory=list)
    resolved_tenant_model: "ResolvedTenantModel | None" = None
    mcp_use_user_credential: bool = False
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
    resumed_continuation_part_ids: frozenset[str] = frozenset()
    # The reclaimed invocation's last persisted turn had already completed.
    resumes_completed_turn: bool = False
    # Set when a per-attempt refinement-event part failed to persist. The
    # final-part ``reflection_history`` is the authoritative audit trail, so a
    # dropped refinement-event row is non-fatal — but it must be visible, not
    # silent, so the summary metadata surfaces it as
    # ``reflection_event_persist_failed``.
    reflection_event_persist_failed: bool = False
    # Plan-staleness cadence for the server-side nudge (root scope only).
    plan_staleness: _PlanStalenessTracker = dataclasses.field(default_factory=_PlanStalenessTracker)
    turn_budget: TurnBudget = dataclasses.field(init=False)

    def __post_init__(self, max_turns: int) -> None:
        self.turn_budget = TurnBudget(
            base_max_turns=max_turns,
            reflection_extension_limit=self.max_reflection_attempts,
            response_guardrail_extension_limit=self.max_response_guardrail_retries,
        )

    def capture_turn_budget_checkpoint(self) -> dict[str, int | bool]:
        """Actual consumed/current rounds and bounded policy counters, never transcript-derived."""
        return {
            "version": 2,
            "effective_reflection": self.effective_reflection,
            **self.turn_budget.to_audit_dict(turn=self.turn_state.turn),
            **{name: getattr(self.turn_state, name) for name in _TURN_CHECKPOINT_STATE_FIELDS},
        }

    @staticmethod
    def parse_turn_budget_checkpoint(checkpoint: Mapping[str, int | bool]) -> tuple[TurnBudget, dict[str, int | bool]]:
        budget_fields = {item.name for item in dataclasses.fields(TurnBudget)}
        audit_fields = budget_fields | {"effective_max_turns", "remaining_turns", "parent_reply_extension_limit"}
        state_fields = _TURN_CHECKPOINT_STATE_FIELDS
        if isinstance(checkpoint, Mapping) and checkpoint.get("version") == 1:
            state_fields = {
                name: kind for name, kind in state_fields.items() if name != "generated_artifact_repair_pending"
            }
        if not isinstance(checkpoint, Mapping) or set(checkpoint) != (
            audit_fields | set(state_fields) | {"version", "effective_reflection"}
        ):
            raise ValueError("Invalid native turn-budget checkpoint fields")
        if type(checkpoint["effective_reflection"]) is not bool:
            raise ValueError("Invalid admitted native reflection mode")
        for name in audit_fields | {"version"}:
            if type(checkpoint[name]) is not int or checkpoint[name] < 0:
                raise ValueError("Native turn-budget counters must be non-negative integers")
        for name, expected_type in state_fields.items():
            value = checkpoint[name]
            if type(value) is not expected_type or (expected_type is int and value < 0):
                raise ValueError("Invalid native turn-state counter")
        if checkpoint["version"] not in (1, 2) or checkpoint["turn"] < 1:
            raise ValueError("Invalid native turn-budget checkpoint version or model round")
        budget = TurnBudget(**{name: checkpoint[name] for name in budget_fields})
        if (
            not budget.enabled
            or checkpoint["turn"] > budget.effective_max_turns
            or budget.reflection_extensions_granted > budget.reflection_extension_limit
            or budget.response_guardrail_extensions_granted > budget.response_guardrail_extension_limit
            or budget.completion_continuation_rechecks > budget.completion_continuation_recheck_limit
            or budget.completion_continuation_extensions_granted > budget.completion_continuation_rechecks
            or budget.parent_reply_extensions_granted > budget.parent_reply_extension_limit
            or checkpoint["forced_final_attempts"] > checkpoint["forced_final_attempt_limit"]
            or checkpoint["forced_final_empty_retries"] > checkpoint["forced_final_attempts"]
            or checkpoint["forced_final_guardrail_retries"] > budget.response_guardrail_extension_limit
            or budget.to_audit_dict(turn=checkpoint["turn"]) != {name: checkpoint[name] for name in audit_fields}
        ):
            raise ValueError("Native turn-budget checkpoint exceeds its admitted policy")
        state = {name: checkpoint[name] for name in state_fields}
        if checkpoint["version"] == 1:
            # Version 1 records cumulative repair attempts, not the private phase.
            # Preserve its released behavior; new failures capture the v2 guard.
            state["generated_artifact_repair_pending"] = False
        return budget, state

    def restore_turn_budget_checkpoint(self, checkpoint: Mapping[str, int | bool]) -> None:
        budget, state = self.parse_turn_budget_checkpoint(checkpoint)
        self.turn_budget = budget
        self.max_reflection_attempts = budget.reflection_extension_limit
        self.max_response_guardrail_retries = budget.response_guardrail_extension_limit
        self.effective_reflection = cast(bool, checkpoint["effective_reflection"])
        for name, value in state.items():
            setattr(self.turn_state, name, value)
