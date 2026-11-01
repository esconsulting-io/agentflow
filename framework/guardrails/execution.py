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
from framework.execution.scoped_runtime import resource_is_enabled_by_runtime_decisions, runtime_resource_decisions
from framework.guardrails import prompt_guardrails
from framework.guardrails.config import validate_guardrail_config
from framework.guardrails.constants import (
    GUARDRAIL_BLOCK_STATE,
    GUARDRAIL_CAUTION_STATE,
    GUARDRAIL_CLEAR_STATE,
)
from framework.guardrails.definition import (
    GUARDRAIL_CADENCES,
    DeterministicGuardrailEvaluator,
    GuardrailCadence,
    GuardrailDefinition,
    GuardrailEvaluatorType,
    GuardrailExecutionMode,
    GuardrailStage,
)
from framework.guardrails.definitions import load_guardrail_definitions
from framework.guardrails.plan_cache import list_active_agent_guardrails_cached
from framework.guardrails.types import GuardrailRuntimeSettings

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
    resource_id: str | None = None
    deterministic_evaluator: DeterministicGuardrailEvaluator | None = None
    user_prompt_only: bool = False
    mandatory: bool = False
    tenant_enabled: bool = True

    def __post_init__(self) -> None:
        if self.evaluator_type == "llm":
            if not isinstance(self.policy, str) or not self.policy or not isinstance(self.model, str) or not self.model:
                raise ValueError(f"LLM guardrail {self.slug!r} has incomplete evaluator settings")
            if self.deterministic_evaluator is not None:
                raise ValueError(f"LLM guardrail {self.slug!r} cannot declare a deterministic evaluator")
        else:
            if self.policy is not None or self.model is not None:
                raise ValueError(f"Deterministic guardrail {self.slug!r} cannot declare LLM settings")
            if self.deterministic_evaluator is None:
                raise ValueError(f"Deterministic guardrail {self.slug!r} requires an evaluator")


@dataclass(frozen=True, slots=True)
class GuardrailExecutionPlan:
    prompt_blocking: tuple[GuardrailRuntime, ...] = ()
    prompt_background: tuple[GuardrailRuntime, ...] = ()
    response_blocking: tuple[GuardrailRuntime, ...] = ()
    response_background: tuple[GuardrailRuntime, ...] = ()

    def for_turn(self, *, is_first_message: bool) -> GuardrailExecutionPlan:
        """Narrow the agent's plan to the guardrails this turn should run.

        Cadence is the only per-turn dimension: ``once_per_conversation``
        guardrails run on the first message and are dropped afterwards. It is
        a pure post-filter over an already-resolved plan, which is why the
        resolve is cacheable per agent and this is not.
        """
        if is_first_message:
            return self

        def _every_turn(items: tuple[GuardrailRuntime, ...]) -> tuple[GuardrailRuntime, ...]:
            return tuple(item for item in items if item.cadence == "every_turn")

        return GuardrailExecutionPlan(
            prompt_blocking=_every_turn(self.prompt_blocking),
            prompt_background=_every_turn(self.prompt_background),
            response_blocking=_every_turn(self.response_blocking),
            response_background=_every_turn(self.response_background),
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


def _runtime_from_row(
    row: dict[str, object],
    definitions: Mapping[str, GuardrailDefinition],
) -> GuardrailRuntime:
    slug = row.get("slug")
    if not isinstance(slug, str) or slug not in definitions:
        raise ValueError(f"Unknown guardrail instance: {slug!r}")
    definition = definitions[slug]
    stage = row.get("stage")
    if stage not in ("prompt", "response"):
        raise ValueError(f"Guardrail {slug!r} has invalid stage")
    execution_mode = row.get("execution_mode")
    if execution_mode not in ("blocking", "background"):
        raise ValueError(f"Guardrail {slug!r} has invalid execution_mode")
    evaluator_type = row.get("evaluator_type")
    if evaluator_type not in ("llm", "deterministic"):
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
    # ``row`` is the plan cache's own row, shared across every caller in the
    # tenant rather than deep-copied per read. Park a read-only view on the
    # runtime so an evaluator cannot rewrite the entry everyone else reads.
    config = MappingProxyType(validate_guardrail_config(definition, row.get("config")))
    tenant_enabled = row.get("tenant_enabled")
    if not isinstance(tenant_enabled, bool):
        raise ValueError(f"Guardrail {slug!r} requires tenant enablement")
    return GuardrailRuntime(
        slug=slug,
        resource_id=str(row.get("id") or slug),
        stage=cast(GuardrailStage, stage),
        execution_mode=cast(GuardrailExecutionMode, execution_mode),
        evaluator_type=cast(GuardrailEvaluatorType, evaluator_type),
        cadence=cast(GuardrailCadence, cadence),
        policy=policy,
        model=model,
        config=config,
        replacement_message=replacement_message,
        deterministic_evaluator=definition.deterministic_evaluator if evaluator_type == "deterministic" else None,
        user_prompt_only=definition.user_prompt_only,
        mandatory=definition.mandatory,
        tenant_enabled=tenant_enabled,
    )


async def resolve_guardrail_execution_plan(agent_id: str | None) -> GuardrailExecutionPlan:
    """Resolve every guardrail assigned to this agent and enabled for this caller.

    Turn-scoped narrowing is not done here: cadence is a pure post-filter, so
    it lives in ``GuardrailExecutionPlan.for_turn``. Keeping it out means this
    result depends only on the agent and the caller's resource decisions,
    which is what makes the row read behind it cacheable.
    """
    if agent_id is None:
        return GuardrailExecutionPlan()
    db = await get_database()
    definitions = {definition.slug: definition for definition in load_guardrail_definitions()}
    resource_decisions = runtime_resource_decisions(get_auth_principal())
    guardrails = [
        guardrail
        for row in await list_active_agent_guardrails_cached(db, agent_id)
        if (guardrail := _runtime_from_row(row, definitions)).mandatory
        or guardrail.tenant_enabled
        and resource_is_enabled_by_runtime_decisions(
            resource_decisions,
            resource_type="guardrail",
            resource_name=guardrail.slug,
            resource_id=guardrail.resource_id or guardrail.slug,
        )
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
    tenant: str | None = None,
    conversation_id: str | None = None,
    root_call_id: str | None = None,
    model_policy: TenantModelPolicy | None = None,
) -> GuardrailEvaluation:
    decisions = runtime_resource_decisions(get_auth_principal())
    guardrails = tuple(
        guardrail
        for guardrail in guardrails
        if guardrail.mandatory
        or guardrail.tenant_enabled
        and resource_is_enabled_by_runtime_decisions(
            decisions,
            resource_type="guardrail",
            resource_name=guardrail.slug,
            resource_id=guardrail.resource_id or guardrail.slug,
        )
    )
    if not guardrails:
        return GuardrailEvaluation(passed=True)
    if any(item.stage != stage for item in guardrails):
        raise ValueError(f"{stage} evaluation received a guardrail for another stage")

    deterministic = [item for item in guardrails if item.evaluator_type == "deterministic"]
    llm_guardrails = [item for item in guardrails if item.evaluator_type == "llm"]
    results = [_evaluate_deterministic(content, item) for item in deterministic]
    if llm_guardrails:
        if not tenant or not conversation_id or not root_call_id:
            raise ValueError("LLM guardrail evaluation requires tenant, conversation_id, and root_call_id")
        settings: dict[str, GuardrailRuntimeSettings] = {}
        for item in llm_guardrails:
            assert item.policy is not None and item.model is not None
            settings[item.slug] = GuardrailRuntimeSettings(
                policy=item.policy,
                model=item.model,
                replacement_message=item.replacement_message,
            )
        verdict = await prompt_guardrails.evaluate_guardrail_policies(
            user_text=content,
            guardrail_settings=settings,
            tenant=tenant,
            conversation_id=conversation_id,
            root_call_id=root_call_id,
            model_policy=model_policy,
            content_stage=stage,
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
    return GuardrailEvaluation(
        passed=False,
        state=GUARDRAIL_BLOCK_STATE,
        triggered_guardrail_ids=tuple(
            guardrail_id for result in failed for guardrail_id in result.triggered_guardrail_ids
        ),
        feedback=tuple(message for result in failed for message in result.feedback),
        replacement_message=failed[0].replacement_message,
    )


async def record_guardrail_run_evaluation(
    run_id: str | None,
    guardrails: tuple[GuardrailRuntime, ...],
    *,
    stage: GuardrailStage,
    execution_mode: GuardrailExecutionMode,
    started_at: float,
    evaluation: GuardrailEvaluation | None = None,
    status: str | None = None,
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
            status = "flagged" if stage == "response" and execution_mode == "background" else "blocked"
        elif evaluation.state == GUARDRAIL_CAUTION_STATE:
            status = "caution"
        else:
            status = "allowed"

    from framework.services.conversation_service import ConversationService
    from framework.utils.datetime_utils import utc_now_naive

    payload: dict[str, object] = {
        "status": status,
        "stage": stage,
        "execution_mode": execution_mode,
        "guardrail_ids": [guardrail.slug for guardrail in guardrails],
        "latency_ms": int((time.perf_counter() - started_at) * 1000),
        "evaluated_at": utc_now_naive().isoformat(),
    }
    if evaluation is not None:
        payload.update(
            {
                "state": evaluation.state,
                "label": evaluation.label,
                "triggered_guardrail_ids": list(evaluation.triggered_guardrail_ids),
            }
        )
        if evaluation.evidence is not None:
            payload["evidence"] = evaluation.evidence
    if attempt is not None:
        payload["attempt"] = attempt
    if error_type is not None:
        payload["error_type"] = error_type
    if error_message is not None:
        payload["error_message"] = error_message

    await ConversationService.record_run_guardrail_evaluation(
        run_id,
        f"{stage}:{execution_mode}",
        payload,
    )
