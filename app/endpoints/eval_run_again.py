"""The questions and model configurations a "run again" evaluation request inherits from its source run."""

from __future__ import annotations

from pydantic import ValidationError

from app.api_errors import ApiError
from app.endpoints.shared import AgentRuntimeOverrides
from framework.error_codes import ErrorCode
from framework.evals.run_requests import EvaluationRunCreateRequest
from framework.llm.llm_config import LLMGenerationConfig
from framework.models.evaluation_configuration import EvaluationAgentConfiguration
from framework.models.evaluation_lab import EvaluationLabRunLink
from framework.services.evaluation_run_service import (
    EvaluationModelConfig,
    EvaluationQuestionInput,
    EvaluationRunService,
)
from framework.utils.json_types import JsonObject


async def run_again_questions(request: EvaluationRunCreateRequest) -> list[EvaluationQuestionInput] | None:
    if request.source_run_id is None:
        return None
    source = await EvaluationRunService.get_run(run_id=request.source_run_id)
    if source is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Original evaluation run was not found")
    if source.agent_configuration is not None and source.agent_configuration.get("skill_preview") is not None:
        raise ApiError(409, ErrorCode.CONFLICT, "Start or recover skill previews from their draft Save panel")
    if request.use_current_question_sets:
        return None
    if request.question_set_ids != source.question_set_ids:
        raise ApiError(
            422,
            ErrorCode.REQUEST_INVALID,
            "Choose the original question sets or omit source_run_id to use different sets",
        )
    try:
        return [
            EvaluationQuestionInput(
                turns=q.turns,
                scenario_id=q.scenario_id,
                eval_environment=q.eval_environment,
                tool_mocks=q.tool_mocks,
                tool_effects_mode=q.tool_effects_mode,
            )
            for q in source.questions[:: source.trials_per_question]
        ]
    except ValidationError as exc:
        raise ApiError(
            409,
            ErrorCode.CONFLICT,
            "Historical questions do not meet the current evaluation contract; create a new question set.",
        ) from exc


async def run_again_configurations(
    request: EvaluationRunCreateRequest,
) -> tuple[list[EvaluationModelConfig], JsonObject | None, JsonObject | None, JsonObject | None]:
    source = await EvaluationRunService.get_run(run_id=request.source_run_id) if request.source_run_id else None
    if request.source_run_id and source is None:
        raise ApiError(404, ErrorCode.NOT_FOUND, "Original evaluation run was not found")
    originals = (
        {
            attempt.candidate_position: attempt
            for question in source.questions
            for attempt in question.candidate_attempts
        }
        if source is not None
        else {}
    )
    configurations = []
    source_link = (
        EvaluationLabRunLink.model_validate(source.source_evaluation)
        if source is not None and getattr(source, "source_evaluation", None)
        else None
    )
    linked_candidates = []
    for candidate in request.candidates:
        original = originals.get(candidate.source_candidate_position)
        if candidate.source_candidate_position is not None and (
            original is None or original.agent_id != request.agent_id
        ):
            raise ApiError(422, ErrorCode.REQUEST_INVALID, "The source configuration must belong to this run and agent")
        if original is not None:
            inherited = {
                **(original.request_overrides if original.request_overrides is not None else {}),
                "model": candidate.model_id,
                "reasoning": candidate.reasoning,
            }
            try:
                AgentRuntimeOverrides.model_validate(
                    {key: value for key, value in inherited.items() if key in AgentRuntimeOverrides.model_fields}
                )
                LLMGenerationConfig.model_validate(
                    {key: value for key, value in inherited.items() if key in LLMGenerationConfig.model_fields}
                )
            except ValueError as exc:
                raise ApiError(
                    422, ErrorCode.REQUEST_INVALID, f"Inherited settings cannot run with {candidate.model_id}: {exc}"
                ) from exc
        configurations.append(
            EvaluationModelConfig(
                model_id=candidate.model_id,
                reasoning=candidate.reasoning,
                request_overrides=original.request_overrides if original is not None else None,
                label=candidate.label if candidate.label is not None or original is None else original.label,
            )
        )
        if source_link is not None:
            if candidate.source_candidate_position is None or candidate.source_candidate_position >= len(
                source_link.candidate_ids
            ):
                raise ApiError(
                    422, ErrorCode.REQUEST_INVALID, "Select the source draft configuration for every model comparison"
                )
            linked_candidates.append(source_link.candidate_ids[candidate.source_candidate_position])
    judge_overrides = await EvaluationRunService.get_judge_request_overrides(run_id=source.id) if source else None
    lineage = None
    if source_link is not None and source is not None:  # a source link only exists for a loaded source
        if request.use_current_question_sets or request.question_set_ids != source.question_set_ids:
            raise ApiError(
                422, ErrorCode.REQUEST_INVALID, "Keep the tested question snapshots when comparing Lab models"
            )
        lineage = source_link.model_copy(
            update={
                "candidate_ids": linked_candidates,
                "baseline_candidate_position": None,
                "trials_per_question": request.trials_per_question,
            }
        ).model_dump(mode="json", exclude_none=True)
    saved_configuration = None
    if source is not None and getattr(source, "agent_configuration", None) is not None:
        saved = EvaluationAgentConfiguration.model_validate(source.agent_configuration)
        saved_configuration = saved.model_copy(
            update={
                "baseline_run_id": saved.baseline_run_id or source.id,
                "purpose": "comparison",
                "source_run_id": source.id,
                "source_candidate_position": None,
            }
        ).model_dump(mode="json")
    return configurations, judge_overrides, lineage, saved_configuration
