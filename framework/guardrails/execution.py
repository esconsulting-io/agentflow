"""Resolved guardrail execution plans and shared evaluator dispatch."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
import time
from types import MappingProxyType
from typing import TYPE_CHECKING, cast

from config.settings import DEFAULT_GUARDRAIL_BACKGROUND_REQUEST_TIMEOUT, DEFAULT_GUARDRAIL_REQUEST_TIMEOUT
from framework.context.tool_context import get_auth_principal
from framework.database.connection import get_database
from framework.execution.scoped_runtime import (
    RuntimeResourceDecision,
    resource_is_enabled_by_runtime_decisions,
    runtime_resource_decisions,
)
from framework.guardrails.config import validate_guardrail_config
from framework.guardrails.constants import (
    GUARDRAIL_BLOCK_STATE,
    GUARDRAIL_CAUTION_STATE,
    GUARDRAIL_CLEAR_STATE,
    GuardrailEvaluationStatus,
)
from framework.guardrails.definition import (
    GUARDRAIL_CADENCES,
    GUARDRAIL_EVALUATOR_TYPES,
    GUARDRAIL_EXECUTION_MODES,
    GUARDRAIL_STAGES,
    DeterministicGuardrailEvaluator,
    GuardrailCadence,
    GuardrailEvaluatorType,
    GuardrailExecutionMode,
    GuardrailStage,
    GuardrailSteering,
    GuardrailViolationAction,
    is_custom_guardrail_slug,
    validate_guardrail_evaluator_settings,
)
from framework.guardrails.definitions import get_guardrail_definition
from framework.guardrails.llm_evaluator import evaluate_guardrail_policies
from framework.guardrails.review import build_guardrail_evaluation_record
from framework.guardrails.validation import validate_guardrail_check_every_n_messages, validate_guardrail_on_violation
from framework.services.conversation_service import ConversationService

if TYPE_CHECKING:
    from framework.services.tenant_llm_service import TenantModelPolicy


@dataclass(frozen=True, slots=True)
class GuardrailRuntime:
    slug: str
    stage: GuardrailStage
    execution_mode: GuardrailExecutionMode
    evaluator_type: GuardrailEvaluatorType
    cadence: GuardrailCadence
    policy: str | None
    model: str | None
    config: Mapping[str, object]
    replacement_message: str
    deterministic_evaluator: DeterministicGuardrailEvaluator | None = None
    user_prompt_only: bool = False
    uses_conversation_context: bool = False
    steering: GuardrailSteering | None = None
    available: bool = True
    check_every_n_messages: int = 1
    on_violation: GuardrailViolationAction = "correct"

    def __post_init__(self) -> None:
        validate_guardrail_evaluator_settings(
            self.slug,
            evaluator_type=self.evaluator_type,
            policy=self.policy,
            model=self.model,
            deterministic_evaluator=self.deterministic_evaluator,
            model_required=True,
        )


@dataclass(frozen=True, slots=True)
class GuardrailExecutionPlan:
    prompt_blocking: tuple[GuardrailRuntime, ...] = ()
    prompt_background: tuple[GuardrailRuntime, ...] = ()
    response_blocking: tuple[GuardrailRuntime, ...] = ()
    response_background: tuple[GuardrailRuntime, ...] = ()

    def needs_user_message_number(self) -> bool:
        return any(
            item.cadence != "every_turn" or item.check_every_n_messages != 1
            for group in (
                self.prompt_blocking,
                self.prompt_background,
                self.response_blocking,
                self.response_background,
            )
            for item in group
        )

    def response_steering(self) -> tuple[str, ...]:
        """The system-prompt instructions the blocking response guardrails derive from their config."""
        return tuple(item.steering(item.config) for item in self.response_blocking if item.steering is not None)

    def for_turn(self, *, user_message_number: int) -> GuardrailExecutionPlan:
        """Narrow the agent's plan to the guardrails this turn should run.

        The ordinal counts user messages from one.
        """

        def applicable(items: tuple[GuardrailRuntime, ...]) -> tuple[GuardrailRuntime, ...]:
            return tuple(
                item
                for item in items
                if (
                    user_message_number <= item.check_every_n_messages
                    if item.cadence == "first_message"
                    else user_message_number % item.check_every_n_messages == 0
                )
            )

        return GuardrailExecutionPlan(
            prompt_blocking=applicable(self.prompt_blocking),
            prompt_background=applicable(self.prompt_background),
            response_blocking=applicable(self.response_blocking),
            response_background=applicable(self.response_background),
        )


@dataclass(frozen=True, slots=True)
class GuardrailEvaluation:
    passed: bool
    state: int = GUARDRAIL_CLEAR_STATE
    label: str = ""
    evidence: str | None = None
    triggered_guardrail_ids: tuple[str, ...] = ()
    feedback: tuple[str, ...] = ()
    replacement_message: str | None = None
    end_turn: bool = False


def prompt_guardrail_groups(
    guardrails: tuple[GuardrailRuntime, ...],
    *,
    agent_input: str,
    user_prompt: str | None,
) -> tuple[tuple[str, tuple[GuardrailRuntime, ...]], ...]:
    """Pair each prompt guardrail with the text it judges.

    ``user_prompt`` is the text the user typed, or ``None`` when no user typed this input (a delegation or a
    follow-up); ``user_prompt_only`` guardrails judge only that text and do not run without it. Every other
    guardrail judges the agent input.
    """
    if user_prompt == agent_input:
        groups = ((agent_input, guardrails),)
    else:
        groups = (
            (agent_input, tuple(item for item in guardrails if not item.user_prompt_only)),
            *(
                ((user_prompt, tuple(item for item in guardrails if item.user_prompt_only)),)
                if user_prompt is not None
                else ()
            ),
        )
    return tuple(group for group in groups if group[1])


def _runtime_from_row(row: dict[str, object]) -> GuardrailRuntime:
    """A runtime guardrail from an active instance joined to its catalog row."""
    slug = row["slug"]
    if not isinstance(slug, str):
        raise ValueError(f"Unknown guardrail instance: {slug!r}")
    definition = get_guardrail_definition(slug)
    if definition is None and not is_custom_guardrail_slug(slug):
        raise ValueError(f"Unknown guardrail instance: {slug!r}")
    stage = row.get("stage")
    if stage not in GUARDRAIL_STAGES:
        raise ValueError(f"Guardrail {slug!r} has invalid stage")
    execution_mode = row.get("execution_mode")
    if execution_mode not in GUARDRAIL_EXECUTION_MODES:
        raise ValueError(f"Guardrail {slug!r} has invalid execution_mode")
    evaluator_type = row.get("evaluator_type")
    if evaluator_type not in GUARDRAIL_EVALUATOR_TYPES or (definition is None and evaluator_type != "llm"):
        raise ValueError(f"Guardrail {slug!r} has invalid evaluator_type")
    cadence = row.get("cadence")
    if cadence not in GUARDRAIL_CADENCES:
        raise ValueError(f"Guardrail {slug!r} has invalid cadence")
    replacement_message = row.get("replacement_message")
    if not isinstance(replacement_message, str) or not replacement_message:
        raise ValueError(f"Guardrail {slug!r} requires a replacement message")
    policy = row.get("policy")
    if policy is not None and not isinstance(policy, str):
        raise ValueError(f"Guardrail {slug!r} policy must be a string or null")
    model = row.get("model")
    if model is not None and not isinstance(model, str):
        raise ValueError(f"Guardrail {slug!r} model must be a string or null")
    # Evaluators receive a read-only view of the assignment's config.
    config = MappingProxyType(validate_guardrail_config(definition, row.get("config")))
    available = row.get("available")
    if not isinstance(available, bool):
        raise ValueError(f"Guardrail {slug!r} requires availability")
    return GuardrailRuntime(
        slug=slug,
        stage=cast(GuardrailStage, stage),
        execution_mode=cast(GuardrailExecutionMode, execution_mode),
        evaluator_type=cast(GuardrailEvaluatorType, evaluator_type),
        cadence=cast(GuardrailCadence, cadence),
        check_every_n_messages=validate_guardrail_check_every_n_messages(row["check_every_n_messages"]),
        on_violation=validate_guardrail_on_violation(row["on_violation"]),
        policy=policy,
        model=model,
        config=config,
        replacement_message=replacement_message,
        deterministic_evaluator=definition.deterministic_evaluator if definition else None,
        user_prompt_only=definition.user_prompt_only if definition else False,
        # A tenant-authored guardrail has no definition; it judges a prompt in the context of the dialogue.
        uses_conversation_context=definition.uses_conversation_context if definition else True,
        steering=definition.steering if definition else None,
        available=available,
    )


def _guardrail_runs_for_caller(
    guardrail: GuardrailRuntime,
    decisions: dict[tuple[str, str], RuntimeResourceDecision],
) -> bool:
    """A guardrail runs when it is available and the caller's decisions do not disable it."""
    return guardrail.available and resource_is_enabled_by_runtime_decisions(
        decisions,
        resource_type="guardrail",
        resource_name=guardrail.slug,
    )


async def resolve_guardrail_execution_plan(agent_id: str | None) -> GuardrailExecutionPlan:
    """Resolve every guardrail assigned to this agent that runs for this caller.

    Turn-scoped narrowing is not done here: cadence is a pure post-filter, so
    it lives in ``GuardrailExecutionPlan.for_turn``. Keeping it out means this
    result depends only on the agent's committed assignments and the caller's
    resource decisions.
    """
    if agent_id is None:
        return GuardrailExecutionPlan()
    db = await get_database()
    decisions = runtime_resource_decisions(get_auth_principal())
    guardrails = [
        guardrail
        for row in await db.list_active_agent_guardrails(agent_id)
        if _guardrail_runs_for_caller(guardrail := _runtime_from_row(row), decisions)
    ]
    return GuardrailExecutionPlan(
        prompt_blocking=tuple(
            item for item in guardrails if item.stage == "prompt" and item.execution_mode == "blocking"
        ),
        prompt_background=tuple(
            item for item in guardrails if item.stage == "prompt" and item.execution_mode == "background"
        ),
        response_blocking=tuple(
            item for item in guardrails if item.stage == "response" and item.execution_mode == "blocking"
        ),
        response_background=tuple(
            item for item in guardrails if item.stage == "response" and item.execution_mode == "background"
        ),
    )


def _evaluate_deterministic(content: str, guardrail: GuardrailRuntime) -> GuardrailEvaluation:
    evaluator = guardrail.deterministic_evaluator
    if evaluator is None:
        raise ValueError(f"No deterministic evaluator is registered for {guardrail.slug!r}")
    feedback = evaluator(content, guardrail.config)
    if not feedback:
        return GuardrailEvaluation(passed=True)
    return GuardrailEvaluation(
        passed=False,
        triggered_guardrail_ids=(guardrail.slug,),
        feedback=feedback,
        replacement_message=guardrail.replacement_message,
    )


async def evaluate_guardrails(
    content: str,
    guardrails: tuple[GuardrailRuntime, ...],
    *,
    stage: GuardrailStage,
    tenant: str | None,
    conversation_id: str | None,
    root_call_id: str | None,
    model_policy: TenantModelPolicy | None,
    conversation_context: tuple[dict[str, str], ...],
) -> GuardrailEvaluation:
    """Evaluate ``content`` against guardrails already resolved for this caller by the execution plan.

    When several failing guardrails replace the response, the one whose slug sorts first supplies the replacement;
    the execution plan lists guardrails by slug.
    """
    if not guardrails:
        return GuardrailEvaluation(passed=True)
    if any(item.stage != stage for item in guardrails):
        raise ValueError(f"{stage} evaluation received a guardrail for another stage")

    results = [_evaluate_deterministic(content, item) for item in guardrails if item.evaluator_type == "deterministic"]
    llm_guardrails = tuple(item for item in guardrails if item.evaluator_type == "llm")
    if llm_guardrails:
        if not tenant or not conversation_id or not root_call_id:
            raise ValueError("LLM guardrail evaluation requires tenant, conversation_id, and root_call_id")
        verdict = await evaluate_guardrail_policies(
            user_text=content,
            guardrails=llm_guardrails,
            tenant=tenant,
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            model_policy=model_policy,
            content_stage=stage,
            conversation_context=conversation_context,
            # Native strict-output providers may compile a cold schema before
            # returning anything. Only detached checks get that longer window;
            # a blocking or mixed-mode evaluation keeps the interactive budget.
            request_timeout=(
                DEFAULT_GUARDRAIL_BACKGROUND_REQUEST_TIMEOUT
                if all(item.execution_mode == "background" for item in guardrails)
                else DEFAULT_GUARDRAIL_REQUEST_TIMEOUT
            ),
        )
        if verdict.state == GUARDRAIL_BLOCK_STATE:
            # A non-clear verdict names at least one active guardrail and carries a label or evidence.
            triggered = verdict.triggered_guardrail_ids
            results.append(
                GuardrailEvaluation(
                    passed=False,
                    state=verdict.state,
                    label=verdict.label,
                    evidence=verdict.evidence,
                    triggered_guardrail_ids=triggered,
                    feedback=(verdict.evidence if verdict.evidence is not None else verdict.label,),
                    replacement_message=next(
                        item.replacement_message for item in llm_guardrails if item.slug in triggered
                    ),
                )
            )
        elif verdict.state == GUARDRAIL_CAUTION_STATE:
            results.append(
                GuardrailEvaluation(
                    passed=True,
                    state=verdict.state,
                    label=verdict.label,
                    evidence=verdict.evidence,
                )
            )
    failed = [result for result in results if not result.passed]
    if not failed:
        return next(
            (result for result in results if result.state == GUARDRAIL_CAUTION_STATE),
            GuardrailEvaluation(passed=True),
        )
    evidence_result = next((result for result in failed if result.label or result.evidence), failed[0])
    triggered_ids = tuple(guardrail_id for result in failed for guardrail_id in result.triggered_guardrail_ids)
    terminal = next(
        (
            item
            for item in guardrails
            if item.stage == "response" and item.on_violation == "replace" and item.slug in triggered_ids
        ),
        None,
    )
    return GuardrailEvaluation(
        passed=False,
        state=GUARDRAIL_BLOCK_STATE,
        label=evidence_result.label,
        evidence=evidence_result.evidence,
        triggered_guardrail_ids=triggered_ids,
        feedback=tuple(message for result in failed for message in result.feedback),
        replacement_message=terminal.replacement_message if terminal is not None else failed[0].replacement_message,
        end_turn=terminal is not None,
    )


async def record_guardrail_run_evaluation(
    run_id: str | None,
    guardrails: tuple[GuardrailRuntime, ...],
    *,
    stage: GuardrailStage,
    execution_mode: GuardrailExecutionMode,
    started_at: float,
    evaluation: GuardrailEvaluation | None = None,
    status: GuardrailEvaluationStatus | None = None,
    attempt: int | None = None,
    error_type: str | None = None,
    error_message: str | None = None,
    remediation_skip_reason: str | None = None,
) -> None:
    """Persist the latest outcome and its stage/mode on a conversation run.

    Without an explicit ``status``, a positive blocking verdict is ``blocked`` and a positive background verdict is
    ``flagged``: a background check replaces nothing by itself, so only the step that replaces an answer records
    that it did.
    """
    if run_id is None:
        return
    if status is None:
        if evaluation is None:
            raise ValueError("evaluation or status is required")
        if evaluation.state == GUARDRAIL_BLOCK_STATE:
            status = (
                GuardrailEvaluationStatus.FLAGGED
                if execution_mode == "background"
                else GuardrailEvaluationStatus.BLOCKED
            )
        elif evaluation.state == GUARDRAIL_CAUTION_STATE:
            status = GuardrailEvaluationStatus.CAUTION
        else:
            status = GuardrailEvaluationStatus.ALLOWED

    payload = build_guardrail_evaluation_record(
        status=status,
        stage=stage,
        execution_mode=execution_mode,
        guardrail_ids=[guardrail.slug for guardrail in guardrails],
        latency_ms=int((time.perf_counter() - started_at) * 1000),
        verdict=evaluation,
        attempt=attempt,
        error_type=error_type,
        error_message=error_message,
        remediation_skip_reason=remediation_skip_reason,
    )
    await ConversationService.record_run_guardrail_evaluation(
        run_id,
        f"{stage}:{execution_mode}",
        payload,
    )
