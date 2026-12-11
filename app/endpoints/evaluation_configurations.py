"""Validate and adopt an evaluated model configuration without a Lab detour."""

from copy import deepcopy
from decimal import Decimal
from typing import Annotated, Any, cast

from fastapi import APIRouter, Depends, Header, Path
from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator
from starlette.requests import Request

from app.api_errors import ApiError, legacy_detail_message
from app.authorization import HUMAN_USER, TENANT_ADMIN, authorize
from app.endpoints import agent_lab as lab, evals
from app.endpoints.execution_principal import get_execution_principal
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.error_codes import ErrorCode
from framework.evals.run_requests import EvaluationRunCreateRequest
from framework.extensions.eval_environments import EvalEnvironmentError
from framework.llm.reasoning import ReasoningConfig
from framework.models.agent_lab_recommendations import AgentLabEffectiveConfig
from framework.services.evaluation_config_integrity import (
    EvaluationConfigurationConflict,
    require_configuration_fingerprint,
)
from framework.services.evaluation_run_service import (
    EvaluationModelConfig,
    EvaluationQuestionSetNotFoundError,
    EvaluationRunService,
)
from framework.utils.validation import is_unpadded_str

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
        return EvaluationRunCreateRequest.validate_question_set_ids(value)

    @field_validator("max_cost_usd")
    @classmethod
    def positive_budget(cls, value: str) -> str:
        EvaluationRunCreateRequest.validate_max_cost_usd(value)
        return value


async def _selected_configuration(
    run_id: str, position: int, current_user: AuthenticatedPrincipal, *, verify_current: bool = True
) -> tuple[Any, Any, dict[str, Any]]:
    run = await evals.require_tenant_evaluation_run(run_id, current_user)
    if run.agent_configuration is not None and run.agent_configuration.get("skill_preview") is not None:
        raise ApiError(
            409,
            ErrorCode.EVALUATION_SKILL_SAVE_REQUIRED,
            "Save the skill from its draft before adopting an agent configuration",
        )
    if run.source_evaluation is not None:
        raise ApiError(
            409,
            ErrorCode.EVALUATION_LAB_REVIEW_REQUIRED,
            "Review this agent draft in Lab before creating an improved agent",
        )
    if cast(str, run.status) != "completed" or not run.questions:
        raise ApiError(
            409,
            ErrorCode.EVALUATION_COMPARISON_INCOMPLETE,
            "Wait for the comparison to finish before selecting a configuration",
        )
    configuration = await EvaluationRunService.get_agent_configuration(run_id=run_id)
    if configuration is None:
        raise ApiError(
            409,
            ErrorCode.EVALUATION_SAVED_CONFIG_MISSING,
            "This run has no saved agent setup. Run a new baseline before continuing",
        )
    selected = None
    signature = None
    for question in run.questions:
        attempt = max(
            (item for item in question.candidate_attempts if item.candidate_position == position),
            key=lambda item: item.attempt_number,
            default=None,
        )
        if attempt is None or attempt.status != "completed":
            raise ApiError(
                409,
                ErrorCode.EVALUATION_CONFIG_ANSWERS_INCOMPLETE,
                "The selected configuration must complete every question",
            )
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
        current_signature = (attempt.agent_id, attempt.model_id, attempt.reasoning, attempt.request_overrides)
        if signature is not None and signature != current_signature:
            raise ApiError(
                409, ErrorCode.EVALUATION_CONFIG_INCONSISTENT, "The selected answers have inconsistent configurations"
            )
        selected, signature = attempt, current_signature
    assert selected is not None
    if selected.model_id is None or selected.agent_id != configuration["agent_id"]:
        raise ApiError(
            409, ErrorCode.EVALUATION_SAVED_CONFIG_MISMATCH, "The selected answers do not match the saved agent setup"
        )
    if verify_current:
        try:
            await require_configuration_fingerprint(
                selected.agent_id, current_user.user_id, configuration["fingerprint"], snapshot=True
            )
        except ValueError as exc:
            raise ApiError(409, ErrorCode.EVALUATION_CONFIG_INVALID, str(exc)) from exc
    return run, selected, configuration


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
            TENANT_ADMIN,
            detail="Tenant admin permission required to create an agent.",
            principal=Depends(get_current_principal),
        ),
    ],
) -> lab.AgentLabPromotedAgent:
    _, attempt, configuration = await _selected_configuration(run_id, candidate_position, current_user)
    overrides = attempt.request_overrides if attempt.request_overrides is not None else {}
    evals.require_recorded_model_in_catalog(attempt.model_id)
    runtime = lab._evaluated_agent_runtime(
        attempt.model_id, ReasoningConfig.model_validate(attempt.reasoning), overrides
    )
    effective = AgentLabEffectiveConfig(
        **{key: value for key, value in overrides.items() if key in AgentLabEffectiveConfig.model_fields}
    )
    return await lab.create_improved_agent(
        source_agent_id=attempt.agent_id,
        name=request.name,
        description=request.description,
        current_user=current_user,
        effective_config=effective,
        runtime_overrides={},
        tested_runtime={**overrides, **runtime.model_dump(mode="json", exclude_none=True)},
        source_config_fingerprint=configuration["fingerprint"],
        fingerprint_snapshot=True,
        runtime_defaults=None,
        creation_metadata={"evaluation_origin": {"run_id": run_id, "candidate_position": candidate_position}},
    )


@router.post(
    "/runs/{run_id}/configurations/{candidate_position}/validate",
    response_model=evals.EvaluationRunResponse,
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
) -> evals.EvaluationRunResponse:
    if idempotency_key != idempotency_key.strip():
        raise ApiError(
            400, ErrorCode.EVALUATION_REQUEST_KEY_INVALID, "Idempotency-Key must not include surrounding whitespace"
        )
    current_user = await get_execution_principal(http_request, current_user)
    source, attempt, configuration = await _selected_configuration(
        run_id, candidate_position, current_user, verify_current=False
    )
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
    return await evals.evaluation_run_response(result)
