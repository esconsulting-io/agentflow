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
from framework.guardrails import prompt_guardrails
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
    GuardrailDefinition,
    GuardrailEvaluatorType,
    GuardrailExecutionMode,
    GuardrailStage,
    is_custom_guardrail_slug,
    validate_guardrail_evaluator_settings,
)
from framework.guardrails.definitions import load_guardrail_definitions
from framework.guardrails.review import build_guardrail_evaluation_record
from framework.guardrails.types import GuardrailRuntimeSettings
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
    mandatory: bool = False
    available: bool = True
    cadence_count: int = 1
    response_violation_action: str = "correct"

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
            item.cadence != "every_turn" or item.cadence_count != 1
            for group in (
                self.prompt_blocking,
                self.prompt_background,
                self.response_blocking,
                self.response_background,
            )
            for item in group
        )

    def for_turn(self, *, user_message_number: int) -> GuardrailExecutionPlan:
        """Narrow the agent's plan to the guardrails this turn should run.

        The ordinal counts user messages from one.
        """

        def applicable(items: tuple[GuardrailRuntime, ...]) -> tuple[GuardrailRuntime, ...]:
            return tuple(
                item
                for item in items
                if (
                    user_message_number <= item.cadence_count
                    if item.cadence == "first_message"
                    else user_message_number % item.cadence_count == 0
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


def _runtime_from_row(
    row: dict[str, object],
    definitions: Mapping[str, GuardrailDefinition],
) -> GuardrailRuntime:
    slug = row.get("slug")
    if not isinstance(slug, str) or (slug not in definitions and not is_custom_guardrail_slug(slug)):
        raise ValueError(f"Unknown guardrail instance: {slug!r}")
    definition = definitions.get(slug)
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
        cadence_count=cast(int, row.get("cadence_count", 1)),
        response_violation_action=cast(str, row.get("response_violation_action", "correct")),
        policy=policy,
        model=model,
        config=config,
        replacement_message=replacement_message,
        deterministic_evaluator=definition.deterministic_evaluator if definition else None,
        user_prompt_only=definition.user_prompt_only if definition else False,
        mandatory=definition.mandatory if definition else False,
        available=available,
    )


def _guardrail_runs_for_caller(
    guardrail: GuardrailRuntime,
    decisions: dict[tuple[str, str], RuntimeResourceDecision],
) -> bool:
    """A mandatory guardrail always runs; others run when available and not disabled by the caller's decisions."""
    return guardrail.mandatory or (
        guardrail.available
        and resource_is_enabled_by_runtime_decisions(
            decisions,
            resource_type="guardrail",
            resource_name=guardrail.slug,
        )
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
    definitions = {definition.slug: definition for definition in load_guardrail_definitions()}
    decisions = runtime_resource_decisions(get_auth_principal())
    guardrails = [
        guardrail
        for row in await db.list_active_agent_guardrails(agent_id)
        if _guardrail_runs_for_caller(guardrail := _runtime_from_row(row, definitions), decisions)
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
    conversation_context: tuple[dict[str, str], ...] = (),
) -> GuardrailEvaluation:
    decisions = runtime_resource_decisions(get_auth_principal())
    guardrails = tuple(guardrail for guardrail in guardrails if _guardrail_runs_for_caller(guardrail, decisions))
    if not guardrails:
        return GuardrailEvaluation(passed=True)
    if any(item.stage != stage for item in guardrails):
        raise ValueError(f"{stage} evaluation received a guardrail for another stage")

    deterministic = [item for item in guardrails if item.evaluator_type == "deterministic"]
    terminal_rules = {
        item.slug: item.replacement_message
        for item in guardrails
        if item.stage == "response"
        and item.execution_mode == "blocking"
        and item.response_violation_action == "replace"
    }
    llm_guardrails = [item for item in guardrails if item.evaluator_type == "llm"]
    results = [_evaluate_deterministic(content, item) for item in deterministic]
    if llm_guardrails:
        if not tenant or not conversation_id or not root_call_id:
            raise ValueError("LLM guardrail evaluation requires tenant, conversation_id, and root_call_id")
        settings: dict[str, GuardrailRuntimeSettings] = {}
        for item in llm_guardrails:
            assert item.policy is not None and item.model is not None
            settings[item.slug] = GuardrailRuntimeSettings(policy=item.policy, model=item.model)
        verdict = await prompt_guardrails.evaluate_guardrail_policies(
            user_text=content,
            guardrail_settings=settings,
            tenant=tenant,
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            model_policy=model_policy,
            content_stage=stage,
            **({"conversation_context": conversation_context} if conversation_context else {}),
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
            triggered = verdict.triggered_guardrail_ids
            replacement = next(
                (item.replacement_message for item in llm_guardrails if item.slug in triggered),
                llm_guardrails[0].replacement_message,
            )
            feedback = verdict.evidence or verdict.label or "The response violated an assigned guardrail."
            results.append(
                GuardrailEvaluation(
                    passed=False,
                    state=verdict.state,
                    label=verdict.label,
                    evidence=verdict.evidence,
                    triggered_guardrail_ids=triggered,
                    feedback=(feedback,),
                    replacement_message=replacement,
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
    terminal_id = next((slug for slug in sorted(terminal_rules) if slug in triggered_ids), None)
    replacement = terminal_rules[terminal_id] if terminal_id is not None else failed[0].replacement_message
    return GuardrailEvaluation(
        passed=False,
        state=GUARDRAIL_BLOCK_STATE,
        label=evidence_result.label,
        evidence=evidence_result.evidence,
        triggered_guardrail_ids=triggered_ids,
        feedback=tuple(message for result in failed for message in result.feedback),
        replacement_message=replacement,
        end_turn=terminal_id is not None,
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
) -> None:
    """Persist the latest outcome and its stage/mode on a conversation run."""
    if run_id is None:
        return
    if status is None:
        if evaluation is None:
            raise ValueError("evaluation or status is required")
        if evaluation.state == GUARDRAIL_BLOCK_STATE:
            status = (
                GuardrailEvaluationStatus.FLAGGED
                if stage == "response" and execution_mode == "background"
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
    )
    await ConversationService.record_run_guardrail_evaluation(
        run_id,
        f"{stage}:{execution_mode}",
        payload,
    )
