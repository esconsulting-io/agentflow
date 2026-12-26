"""Validate, adopt, or apply to its source agent an evaluated candidate configuration without a Lab detour."""

from collections import Counter
from copy import deepcopy
from decimal import Decimal
from typing import Annotated, Any, cast
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator
from starlette.requests import Request

from agentflow_core.agents.agent_lab_source_changes import SourceChangeConflict, source_change_replay
from agentflow_core.app import agent_lab_promotion as promotion
from agentflow_core.app.api_errors import ApiError, legacy_detail_message
from agentflow_core.app.authorization import AGENT_AUTHOR, HUMAN_USER, authorize
from agentflow_core.app.candidate_setup import ResolvedSetup, SavedOn, require_promotable_setup
from agentflow_core.app.endpoints import agent_lab as lab, eval_run_responses, evals
from agentflow_core.app.endpoints.agent_assignment_routes import load_configurable_agent_config
from agentflow_core.app.endpoints.execution_principal import get_execution_principal
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.catalog.agent_catalog_access import AgentResourceNotVisible
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog.evaluation_config_integrity import (
    EvaluationConfigurationConflict,
    require_person_editable_configuration,
)
from agentflow_core.database.connection import get_database
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.agent_lab_source_change import AgentLabSourceApplyIntent
from agentflow_core.evals.environments import EvalEnvironmentError
from agentflow_core.evals.evaluation_lab import EvaluationRunApplyEvidence, EvaluationRunCandidateScore
from agentflow_core.evals.run_models import EvaluationModelConfig
from agentflow_core.evals.run_requests import EvaluationRunCreateRequest, exact_question_set_ids
from agentflow_core.evaluation_runs.evaluation_run_service import (
    EvaluationQuestionSetNotFoundError,
    EvaluationRunService,
)
from agentflow_core.evaluation_runs.reports import latest_candidate_attempts
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.reasoning import ReasoningConfig
from agentflow_core.llm.tenant_resolution import resolve_tenant_model
from agentflow_core.models.candidate_config_overrides import (
    candidate_resource_overrides,
    recorded_setup,
    request_settings,
)
from agentflow_core.utils.canonical_json import sorted_json_sha256
from agentflow_core.utils.json_types import JsonObject
from agentflow_core.utils.validation import is_unpadded_str

router = APIRouter(prefix="/evals", tags=["Evaluations"])


class EvaluationConfigurationAdoptionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: StrictStr = Field(min_length=1, max_length=255)
    description: StrictStr | None = Field(default=None, max_length=2000)

    @field_validator("name")
    @classmethod
    def exact_name(cls, value: str) -> str:
        if not is_unpadded_str(value):
            raise ValueError("Agent name must not contain surrounding whitespace")
        return value


class EvaluationConfigurationValidationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question_set_ids: list[StrictStr] = Field(min_length=1, max_length=20)
    max_cost_usd: StrictStr = Field(pattern=r"^(0|[1-9][0-9]{0,6})(\.[0-9]{1,8})?$")

    @field_validator("question_set_ids")
    @classmethod
    def exact_sets(cls, value: list[str]) -> list[str]:
        return exact_question_set_ids(value)

    @field_validator("max_cost_usd")
    @classmethod
    def positive_budget(cls, value: str) -> str:
        EvaluationRunCreateRequest.validate_max_cost_usd(value)
        return value


async def _run_candidate(
    run_id: str, position: int, principal: AuthenticatedPrincipal
) -> tuple[Any, list[Any], dict[str, Any]]:
    """The run, the candidate's latest attempt at every question and the agent setup the run saved.

    The run must be of the agent itself, not of a draft, and the attempts must share one configuration.
    """
    run = await evals.require_tenant_evaluation_run(run_id, principal)
    if run.agent_configuration is not None and run.agent_configuration.get("skill_preview") is not None:
        raise ApiError(
            409,
            ErrorCode.EVALUATION_SKILL_SAVE_REQUIRED,
            "Save the skill from its draft before selecting an agent configuration",
        )
    if run.source_evaluation is not None:
        raise ApiError(
            409, ErrorCode.EVALUATION_LAB_REVIEW_REQUIRED, "Review this agent draft in Lab before selecting it"
        )
    configuration = await EvaluationRunService.get_agent_configuration(run_id=run_id)
    if configuration is None:
        raise ApiError(
            409,
            ErrorCode.EVALUATION_SAVED_CONFIG_MISSING,
            "This run has no saved agent setup. Run a new baseline before continuing",
        )
    attempts = [
        attempt for attempt in latest_candidate_attempts(run.questions) if attempt.candidate_position == position
    ]
    if not attempts:
        raise ApiError(
            404, ErrorCode.EVAL_CANDIDATE_NOT_FOUND, f"Run '{run_id}' has no candidate at position {position}"
        )
    signatures = {sorted_json_sha256([a.agent_id, a.model_id, a.reasoning, a.request_overrides]) for a in attempts}
    if len(signatures) != 1:
        raise ApiError(
            409, ErrorCode.EVALUATION_CONFIG_INCONSISTENT, "The selected answers have inconsistent configurations"
        )
    if attempts[0].model_id is None or attempts[0].agent_id != configuration["agent_id"]:
        raise ApiError(
            409, ErrorCode.EVALUATION_SAVED_CONFIG_MISMATCH, "The selected answers do not match the saved agent setup"
        )
    return run, attempts, configuration


async def _selected_configuration(
    run_id: str, position: int, current_user: AuthenticatedPrincipal
) -> tuple[Any, Any, dict[str, Any]]:
    """A candidate that completed and was judged on every question of a finished run."""
    run, attempts, configuration = await _run_candidate(run_id, position, current_user)
    # A different model may have failed. Only the selected configuration must be fully scored.
    if cast(str, run.status) not in {"completed", "failed"}:
        raise ApiError(
            409,
            ErrorCode.EVALUATION_COMPARISON_INCOMPLETE,
            "Wait for the comparison to finish before selecting a configuration",
        )
    if len(attempts) != len(run.questions) or any(attempt.status != "completed" for attempt in attempts):
        raise ApiError(
            409,
            ErrorCode.EVALUATION_CONFIG_ANSWERS_INCOMPLETE,
            "The selected configuration must complete every question",
        )
    for attempt in attempts:
        judge = max(attempt.judge_attempts, key=lambda item: item.attempt_number, default=None)
        if judge is None or judge.status != "completed" or judge.verdict is None:
            raise ApiError(
                409,
                ErrorCode.EVALUATION_CONFIG_VERDICTS_INCOMPLETE,
                "Every selected answer must have a verdict before continuing",
            )
        if judge.model_id != run.judge_model_id or judge.reasoning != run.judge_reasoning:
            raise ApiError(
                409,
                ErrorCode.EVALUATION_JUDGE_SETTINGS_CHANGED,
                "Judge settings changed. Run a new comparison under consistent judging settings",
            )
    return run, attempts[-1], configuration


class EvaluationConfigurationApplyRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    request_id: UUID = Field(description="Idempotency identity; repeating it returns the same source change.")
    expected_revision: int = Field(strict=True, ge=1, description="The source agent revision the change replaces.")


async def _promotable_setup(attempt: Any, principal: AuthenticatedPrincipal, saved_on: SavedOn) -> ResolvedSetup | None:
    """The attempt's recorded setup, resolved again for ``principal``; see ``require_promotable_setup``."""
    return await require_promotable_setup(
        recorded_setup(attempt.request_overrides),
        candidate_resource_overrides(request_settings(attempt.request_overrides)),
        agent_id=attempt.agent_id,
        principal=principal,
        location=f"candidate {attempt.candidate_position + 1}",
        saved_on=saved_on,
    )


async def check_run_candidate_adoption(
    run_id: str, candidate_position: int, *, principal: AuthenticatedPrincipal
) -> tuple[Any, JsonObject, ResolvedSetup | None]:
    """The attempt, saved agent configuration and candidate setup a new agent is created from, once every check
    passes.

    The candidate must have completed and been judged on every question, on a model still in the catalog, nothing a
    person can edit on the agent may have changed since the run captured it, and its setup must still resolve to
    what it ran.
    """
    _, attempt, configuration = await _selected_configuration(run_id, candidate_position, principal)
    setup = await _promotable_setup(attempt, principal, "clone")
    try:
        await require_person_editable_configuration(attempt.agent_id, principal.user_id, configuration["definition"])
    except EvaluationConfigurationConflict as exc:
        raise ApiError(409, ErrorCode.EVALUATION_CONFIG_INVALID, str(exc)) from exc
    evals.require_recorded_model_in_catalog(attempt.model_id)
    return attempt, configuration, setup


async def adopt_run_candidate(
    run_id: str,
    candidate_position: int,
    *,
    name: str,
    description: str | None,
    principal: AuthenticatedPrincipal,
) -> lab.AgentLabPromotedAgent:
    """Create a new agent from a completed run candidate, carrying its model, runtime and resource overrides."""
    attempt, configuration, setup = await check_run_candidate_adoption(run_id, candidate_position, principal=principal)
    overrides = request_settings(attempt.request_overrides)
    runtime = promotion.evaluated_agent_runtime(
        attempt.model_id, ReasoningConfig.model_validate(attempt.reasoning), overrides
    )
    try:
        return await promotion.create_improved_agent(
            source_agent_id=attempt.agent_id,
            name=name,
            description=description,
            current_user=principal,
            tested_user_id=principal.user_id,
            effective_config=candidate_resource_overrides(overrides),
            runtime_overrides={},
            tested_runtime={**overrides, **runtime.model_dump(mode="json", exclude_none=True)},
            source_config_fingerprint=configuration["fingerprint"],
            recorded_definition=configuration["definition"],
            runtime_defaults=None,
            creation_metadata={"evaluation_origin": {"run_id": run_id, "candidate_position": candidate_position}},
            setup=setup,
        )
    except AgentResourceNotVisible as exc:
        # A resource the caller cannot see is not found, as when they create an agent with it.
        if exc.tool_ids:
            raise ApiError(404, ErrorCode.TOOL_NOT_FOUND, str(exc), {"tool_ids": list(exc.tool_ids)}) from exc
        raise ApiError(
            404, ErrorCode.KNOWLEDGE_BASE_NOT_FOUND, str(exc), {"knowledge_base_ids": list(exc.knowledge_base_ids)}
        ) from exc


async def check_run_candidate_apply(
    run_id: str, candidate_position: int, *, expected_revision: int, principal: AuthenticatedPrincipal
) -> ResolvedSetup | None:
    """Run every check ``apply_run_candidate_to_source`` makes, without changing anything.

    The candidate must exist with a recorded configuration, nothing a person can edit on the agent may have
    changed since the run captured it (a deploy's own definitions may), and the agent must still be at
    ``expected_revision``, ``principal`` must be the agent's creator or an admin, and the candidate's setup must
    still resolve to what it ran; it is returned. Scores are not checked: the human who approves the apply decides
    from them.
    """
    _, attempts, configuration = await _run_candidate(run_id, candidate_position, principal)
    await load_configurable_agent_config(attempts[0].agent_id, principal)
    setup = await _promotable_setup(attempts[0], principal, "source")
    await _require_unchanged_agent(attempts[0].agent_id, configuration, expected_revision, principal)
    return setup


async def _require_unchanged_agent(
    agent_id: str, configuration: dict[str, Any], expected_revision: int, principal: AuthenticatedPrincipal
) -> None:
    try:
        await require_person_editable_configuration(agent_id, principal.user_id, configuration["definition"])
    except EvaluationConfigurationConflict as exc:
        raise ApiError(409, ErrorCode.EVAL_AGENT_CONFIGURATION_CHANGED, str(exc)) from exc
    agent = await AgentDefinitionStore(await get_database()).get_agent(agent_id)
    if agent is None:
        raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, "The run's agent no longer exists")
    if agent.revision != expected_revision:
        raise ApiError(
            409,
            ErrorCode.AGENT_REVISION_CONFLICT,
            f"The agent is at revision {agent.revision}, not {expected_revision}. Reload before applying.",
        )


async def _run_scores(run: Any) -> list[EvaluationRunCandidateScore]:
    """Each candidate's latest attempts and verdicts as the run's report counts them."""
    completed = Counter(
        attempt.candidate_position
        for attempt in latest_candidate_attempts(run.questions)
        if cast(str, attempt.status) == "completed"
    )
    return [
        EvaluationRunCandidateScore(
            candidate_position=candidate.candidate_position,
            model_id=candidate.model_id,
            reasoning=candidate.reasoning,
            attempts=candidate.planned_attempts,
            completed_attempts=completed[candidate.candidate_position],
            judged_attempts=candidate.scored_attempts,
            passed_attempts=candidate.passed_attempts,
        )
        for candidate in (await EvaluationRunService.get_reports([run]))[run.id].candidates
    ]


async def apply_run_candidate_to_source(
    run_id: str,
    candidate_position: int,
    *,
    expected_revision: int,
    request_id: UUID,
    principal: AuthenticatedPrincipal,
) -> lab.AgentLabPromotedAgent:
    """Apply a run candidate's configuration to the run's agent in place, with a rollback receipt.

    Applies when ``check_run_candidate_apply`` passes, whatever the scores. The candidate's model, runtime
    settings, tool/skill/artifact selection and prompt block changes replace the source's in one revision-fenced
    transaction; the receipt records every candidate's scores at that time, and ``rollback_source_change``
    restores the retained before-state. Repeating ``request_id`` with the same selection returns the original
    receipt.
    """
    run, (attempt, *_), configuration = await _run_candidate(run_id, candidate_position, principal)
    request_sha256 = sorted_json_sha256(
        {
            "run_id": run_id,
            "candidate_position": candidate_position,
            "configuration_fingerprint": configuration["fingerprint"],
        }
    )
    replay = await _source_change_replay(attempt.agent_id, request_id, request_sha256, principal)
    if replay is not None:
        return replay
    try:
        setup = await check_run_candidate_apply(
            run_id, candidate_position, expected_revision=expected_revision, principal=principal
        )
        return await _apply_run_candidate(
            run,
            attempt,
            configuration,
            setup,
            candidate_position=candidate_position,
            expected_revision=expected_revision,
            request_id=request_id,
            request_sha256=request_sha256,
            principal=principal,
        )
    except HTTPException as failure:
        # A concurrent identical apply can commit first and make this request's preflight fail.
        if failure.status_code in (409, 422):
            replay = await _source_change_replay(attempt.agent_id, request_id, request_sha256, principal)
            if replay is not None:
                return replay
        raise


async def _source_change_replay(
    agent_id: str, request_id: UUID, request_sha256: str, principal: AuthenticatedPrincipal
) -> lab.AgentLabPromotedAgent | None:
    try:
        replay = await source_change_replay(agent_id, request_id, request_sha256, principal)
    except SourceChangeConflict as exc:
        raise ApiError(409, ErrorCode.SOURCE_CHANGE_REQUEST_REUSED, str(exc)) from exc
    return await promotion.source_change_result(replay, principal) if replay is not None else None


async def _pins_model(agent_id: str, model_id: str, principal: AuthenticatedPrincipal) -> bool:
    """Whether applying a candidate run on ``model_id`` writes that model into the agent.

    An agent with its own model keeps an explicit model. An agent that follows the workspace default keeps
    following it when the candidate ran on the model that default resolves to now.
    """
    agent = await AgentDefinitionStore(await get_database()).get_agent(agent_id)
    if agent is None:
        raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, "The run's agent no longer exists")
    if agent.llm_config.get("model") is not None:
        return True
    resolved = await resolve_tenant_model(
        principal.tenant_name, None, task=f"agent '{agent.name}'", principal=principal, allow_fallback=True
    )
    return resolved.model != model_id


async def _apply_run_candidate(
    run: Any,
    attempt: Any,
    configuration: dict[str, Any],
    setup: ResolvedSetup | None,
    *,
    candidate_position: int,
    expected_revision: int,
    request_id: UUID,
    request_sha256: str,
    principal: AuthenticatedPrincipal,
) -> lab.AgentLabPromotedAgent:
    evidence = EvaluationRunApplyEvidence(
        origin="evaluation_run",
        run_id=run.id,
        candidate_position=candidate_position,
        source_agent_id=attempt.agent_id,
        question_count=len(run.questions),
        trials_per_question=run.trials_per_question,
        scores=await _run_scores(run),
    )
    overrides = request_settings(attempt.request_overrides)
    evals.require_recorded_model_in_catalog(attempt.model_id)
    runtime = promotion.evaluated_agent_runtime(
        attempt.model_id, ReasoningConfig.model_validate(attempt.reasoning), overrides
    ).model_dump(mode="json", exclude_none=True)
    if not await _pins_model(attempt.agent_id, attempt.model_id, principal):
        runtime.pop("model")
    return await promotion.create_improved_agent(
        source_agent_id=attempt.agent_id,
        name=None,
        description=None,
        current_user=principal,
        tested_user_id=principal.user_id,
        effective_config=candidate_resource_overrides(overrides),
        runtime_overrides={},
        tested_runtime={**overrides, **runtime},
        source_config_fingerprint=configuration["fingerprint"],
        runtime_defaults=None,
        creation_metadata={},
        source_apply=AgentLabSourceApplyIntent(
            request_id=request_id,
            expected_revision=expected_revision,
            request_sha256=request_sha256,
            role="agent",
            evidence=evidence,
        ),
        recorded_definition=configuration["definition"],
        setup=setup,
    )


@router.post(
    "/runs/{run_id}/configurations/{candidate_position}/adopt",
    response_model=lab.AgentLabPromotedAgent,
    status_code=201,
)
async def adopt_evaluation_configuration(
    request: EvaluationConfigurationAdoptionRequest,
    run_id: Annotated[str, Path(min_length=1)],
    candidate_position: Annotated[int, Path(ge=0)],
    current_user: Annotated[
        AuthenticatedPrincipal,
        authorize(
            AGENT_AUTHOR,
            detail="A signed-in user is required to create agents.",
            principal=Depends(get_current_principal),
        ),
    ],
) -> lab.AgentLabPromotedAgent:
    return await adopt_run_candidate(
        run_id, candidate_position, name=request.name, description=request.description, principal=current_user
    )


@router.post(
    "/runs/{run_id}/configurations/{candidate_position}/apply",
    response_model=lab.AgentLabPromotedAgent,
    dependencies=[
        authorize(
            HUMAN_USER,
            detail="Source changes require an explicit user review",
            principal=Depends(get_current_principal),
        ),
    ],
)
async def apply_evaluation_configuration(
    request: EvaluationConfigurationApplyRequest,
    http_request: Request,
    run_id: Annotated[str, Path(min_length=1)],
    candidate_position: Annotated[int, Path(ge=0)],
    current_user: Annotated[
        AuthenticatedPrincipal,
        # The run's agent must also be the caller's own, or the caller an admin.
        authorize(
            AGENT_AUTHOR,
            detail="A signed-in user is required to change the source agent.",
            principal=Depends(get_current_principal),
        ),
    ],
) -> lab.AgentLabPromotedAgent:
    """Apply the candidate to the run's agent in place; roll back with the receipt's lab-source-changes route."""
    return await apply_run_candidate_to_source(
        run_id,
        candidate_position,
        expected_revision=request.expected_revision,
        request_id=request.request_id,
        principal=await get_execution_principal(http_request, current_user),
    )


@router.post(
    "/runs/{run_id}/configurations/{candidate_position}/validate",
    response_model=eval_run_responses.EvaluationRunResponse,
    status_code=202,
)
async def validate_evaluation_configuration(
    request: EvaluationConfigurationValidationRequest,
    http_request: Request,
    run_id: Annotated[str, Path(min_length=1)],
    candidate_position: Annotated[int, Path(ge=0)],
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
    current_user: Annotated[
        AuthenticatedPrincipal,
        authorize(
            HUMAN_USER,
            detail="Evaluation runs require a user principal.",
            principal=Depends(get_current_principal),
        ),
    ],
) -> eval_run_responses.EvaluationRunResponse:
    if idempotency_key != idempotency_key.strip():
        raise ApiError(
            400, ErrorCode.EVALUATION_REQUEST_KEY_INVALID, "Idempotency-Key must not include surrounding whitespace"
        )
    current_user = await get_execution_principal(http_request, current_user)
    source, attempt, configuration = await _selected_configuration(run_id, candidate_position, current_user)
    if set(request.question_set_ids) & set(source.question_set_ids):
        raise ApiError(
            422, ErrorCode.EVALUATION_QUESTION_SETS_DUPLICATED, "Choose different question sets for this check"
        )
    await evals.require_runnable_evaluation_models(
        current_user.tenant_name,
        principal=current_user,
        candidate_model_ids=[attempt.model_id],
        judge_model_ids=[source.judge_model_id],
    )
    configuration = {
        **deepcopy(configuration),
        "baseline_run_id": configuration.get("baseline_run_id") or source.id,
        "source_run_id": source.id,
        "source_candidate_position": candidate_position,
        "purpose": "validation",
    }
    try:
        result_id = await EvaluationRunService.create_run(
            agent_id=attempt.agent_id,
            candidates=[
                EvaluationModelConfig(
                    model_id=attempt.model_id,
                    reasoning=ReasoningConfig.model_validate(attempt.reasoning),
                    request_overrides=attempt.request_overrides,
                    label=attempt.label,
                )
            ],
            judge_agent_id=max(attempt.judge_attempts, key=lambda item: item.attempt_number).judge_agent_id,
            judge=EvaluationModelConfig(
                model_id=source.judge_model_id,
                reasoning=ReasoningConfig.model_validate(source.judge_reasoning),
                request_overrides=await EvaluationRunService.get_judge_request_overrides(run_id=source.id),
            ),
            execution_principal=current_user,
            question_set_ids=request.question_set_ids,
            max_cost_usd=Decimal(request.max_cost_usd),
            idempotency_key=idempotency_key,
            record_agent_configuration=True,
            agent_configuration=configuration,
        )
    except EvaluationQuestionSetNotFoundError as exc:
        raise ApiError(
            404, ErrorCode.EVALUATION_QUESTION_SET_NOT_FOUND, f"Evaluation question set '{exc.args[0]}' was not found"
        ) from exc
    except EvalEnvironmentError as exc:
        error_detail = {"code": "eval_environment_unavailable", "message": str(exc)}
        raise ApiError(
            409,
            ErrorCode.EVAL_ENVIRONMENT_UNAVAILABLE,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
        ) from exc
    except EvaluationConfigurationConflict as exc:
        raise ApiError(409, ErrorCode.EVALUATION_RUN_REQUEST_INVALID, str(exc)) from exc
    except ValueError as exc:
        raise ApiError(422, ErrorCode.EVALUATION_CONFIG_INVALID, str(exc)) from exc
    result = await EvaluationRunService.get_run(run_id=result_id)
    if result is None:
        raise RuntimeError("The queued validation run is unavailable")
    return await eval_run_responses.evaluation_run_response(result)
