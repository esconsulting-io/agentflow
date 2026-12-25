"""Validate the evaluated winner before promotion."""

from typing import Any, NamedTuple, cast

from pydantic import ValidationError

from agentflow_core.app import agent_lab_promotion as promotion, agent_lab_sessions
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.candidate_config import candidate_execution
from agentflow_core.app.endpoints import evals
from agentflow_core.app.endpoints.shared import AgentRuntimeOverrides
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.candidate_verdicts import latest_judged_attempt
from agentflow_core.evals.evaluation_lab import EvaluationLabRunLink, EvaluationLabSource
from agentflow_core.evals.judge_contract import EvaluationJudgeContract
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.llm.llm_config import merge_inherited_llm_config
from agentflow_core.llm.reasoning import (
    ReasoningConfig,
)
from agentflow_core.models.candidate_config_overrides import (
    SETUP_KEY,
    CandidateConfigOverrides,
)
from agentflow_core.utils.invariants import present


def _execution_config(source: EvaluationLabSource, response: Any) -> tuple[str, ReasoningConfig, dict[str, Any]]:
    effective = response.effective_config if response.effective_config is not None else CandidateConfigOverrides()
    changes = {
        **(response.runtime_overrides.model_dump(exclude_none=True) if response.runtime_overrides is not None else {}),
        **effective.runtime_values(),
    }
    merged = merge_inherited_llm_config(source.runtime_overrides, changes)
    model = merged.get("model")
    if isinstance(model, str):
        evals.require_recorded_model_in_catalog(model)
    model_id, reasoning, overrides = candidate_execution(
        AgentRuntimeOverrides.model_validate(merged),
        effective,
        inherited_request_overrides=source.request_overrides,
    )
    if response.setup is not None:
        overrides[SETUP_KEY] = response.setup.model_dump(mode="json")
    return model_id, reasoning, overrides


async def _selected_configuration(
    session_id: str,
    candidate_id: str,
    run_id: str,
    position: int,
    expected_overrides: dict[str, Any],
    fingerprint: str | None,
) -> tuple[str, ReasoningConfig, dict[str, Any]]:
    """Resolve a fully judged slot only through its server-owned Lab lineage."""
    run = cast(Any, await EvaluationRunService.get_run(run_id=run_id))
    if run is None or run.status != "completed" or not run.questions or not run.source_evaluation:
        raise ApiError(409, ErrorCode.AGENT_LAB_VALIDATION_INCOMPLETE, "The selected evaluation has not completed")
    link = EvaluationLabRunLink.model_validate(run.source_evaluation)
    if (
        link.session_id != session_id
        or position < 0
        or position >= len(link.candidate_ids)
        or link.candidate_ids[position] != candidate_id
        or link.scope != "question_set"
        or link.source_config_fingerprint != fingerprint
    ):
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_VALIDATION_CANDIDATE_MISMATCH,
            "The selected configuration does not belong to this tested Lab candidate",
        )
    selected = None
    for question in run.questions:
        attempt, judge = latest_judged_attempt(question, position)
        if attempt is None or attempt.status != "completed" or attempt.request_overrides != expected_overrides:
            raise ApiError(
                409,
                ErrorCode.AGENT_LAB_VALIDATION_INCOMPLETE,
                "The selected configuration changed or did not complete its question-set check",
            )
        if judge is None or judge.status != "completed" or judge.verdict is None:
            raise ApiError(409, ErrorCode.AGENT_LAB_VALIDATION_INCOMPLETE, "Every selected answer must have a verdict")
        model_id = present(attempt.model_id, "a Lab validation attempt runs an explicit model")
        signature = (model_id, attempt.reasoning, expected_overrides)
        if selected is not None and selected != signature:
            raise ApiError(
                409,
                ErrorCode.AGENT_LAB_VALIDATION_CONFIG_INCONSISTENT,
                "The selected evaluation contains inconsistent configurations",
            )
        selected = signature
    if selected is None:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_VALIDATION_INCOMPLETE,
            "The selected evaluation contains no completed configuration",
        )
    return selected[0], ReasoningConfig.model_validate(selected[1]), selected[2]


def _require_paired_improvement(
    run: Any, link: EvaluationLabRunLink, position: int, source: EvaluationLabSource
) -> None:
    baseline_position = link.baseline_candidate_position
    if baseline_position is None or baseline_position < len(link.candidate_ids):
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_PAIRED_BASELINE_REQUIRED,
            "Re-evaluate with a paired baseline before promoting an improved agent",
        )
    model, reasoning, overrides = _execution_config(
        source,
        agent_lab_sessions.AgentLabStoredMessageResponse(
            candidate_id="baseline", message_id="baseline", setup=source.setup
        ),
    )
    if source.judge_contract is None:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_VERSIONED_RUBRIC_REQUIRED,
            "The original judge rubric is unversioned; run a new baseline and create a new Lab session",
        )
    wins = losses = 0
    for question in run.questions:
        verdicts = []
        for slot in (position, baseline_position):
            attempt, judge = latest_judged_attempt(question, slot)
            if attempt is None or attempt.status != "completed":
                raise ApiError(
                    409,
                    ErrorCode.AGENT_LAB_VALIDATION_INCOMPLETE,
                    "The paired baseline and selected draft must complete every validation question",
                )
            if slot == baseline_position and (
                attempt.model_id != model
                or attempt.reasoning != reasoning.model_dump(mode="json")
                or attempt.request_overrides != overrides
            ):
                raise ApiError(
                    409,
                    ErrorCode.AGENT_LAB_PAIRED_BASELINE_MISMATCH,
                    "The paired baseline does not match the preserved source configuration",
                )
            if judge is None or judge.status != "completed" or judge.verdict is None:
                raise ApiError(
                    409,
                    ErrorCode.AGENT_LAB_VALIDATION_INCOMPLETE,
                    "The paired baseline and selected draft require completed verdicts",
                )
            try:
                contract = EvaluationJudgeContract.model_validate(judge.judge_contract)
            except ValidationError as exc:
                raise ApiError(
                    409,
                    ErrorCode.AGENT_LAB_VALIDATION_JUDGE_MISMATCH,
                    "Rejudge every validation answer with the original versioned rubric",
                ) from exc
            if (
                contract != source.judge_contract
                or judge.model_id != source.judge_model_id
                or judge.reasoning != source.judge_reasoning.model_dump(mode="json")
            ):
                raise ApiError(
                    409,
                    ErrorCode.AGENT_LAB_VALIDATION_JUDGE_MISMATCH,
                    "Validation verdicts must use the original judge model, reasoning and rubric",
                )
            verdict = judge.verdict.get("verdict")
            if verdict not in {"pass", "fail"}:
                raise ApiError(
                    409,
                    ErrorCode.AGENT_LAB_VALIDATION_VERDICT_INVALID,
                    "The paired comparison contains an invalid verdict",
                )
            verdicts.append(verdict == "pass")
        wins += verdicts[0] and not verdicts[1]
        losses += verdicts[1] and not verdicts[0]
    if wins <= losses:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_NO_MEASURED_IMPROVEMENT,
            f"No measured improvement over the paired baseline ({wins} improved, {losses} regressed questions)",
        )


class ValidatedLabWinner(NamedTuple):
    runtime: AgentRuntimeOverrides
    overrides: dict[str, Any]
    run: Any
    candidate_position: int
    baseline_position: int
    trials_per_question: int = 1


async def require_evaluated_lab_winner(
    conversation: Any,
    candidate_id: str,
    response: Any,
    *,
    evaluation_run_id: str | None = None,
    candidate_position: int | None = None,
) -> ValidatedLabWinner:
    """A completed, fully judged question-set run must match the configuration being promoted."""
    payload = agent_lab_sessions.agent_lab_payload(conversation)
    source = EvaluationLabSource.model_validate(payload["evaluation_source"])
    candidate = next((c for c in agent_lab_sessions.stored_candidates(conversation) if c.id == candidate_id), None)
    if candidate is None:
        raise ApiError(404, ErrorCode.AGENT_LAB_CANDIDATE_NOT_FOUND, "Agent Lab candidate not found")
    await agent_lab_sessions.require_source_unchanged(
        source, candidate.agent_id, present(conversation.owner_user_id, "an Agent Lab session belongs to its creator")
    )
    model, reasoning, overrides = _execution_config(source, response)
    explicit_selection = evaluation_run_id is not None
    if evaluation_run_id is None:
        references = await EvaluationRunService.list_lab_evaluations(session_id=conversation.id)
        reference = next(
            (
                r
                for r in reversed(references)
                if r.scope == "question_set"
                and r.validation_question_set_ids is not None
                and r.status == "completed"
                and candidate_id in r.candidate_ids
            ),
            None,
        )
        if reference is None:
            raise ApiError(
                409,
                ErrorCode.AGENT_LAB_VALIDATION_INCOMPLETE,
                "Evaluate this configuration on the question set before creating an improved agent",
            )
        evaluation_run_id = reference.run_id
        candidate_position = reference.candidate_ids.index(candidate_id)
    run = cast(Any, await EvaluationRunService.get_run(run_id=evaluation_run_id))
    if run is None or run.status != "completed":
        raise ApiError(409, ErrorCode.AGENT_LAB_VALIDATION_INCOMPLETE, "Question-set validation has not completed")
    original = cast(Any, await EvaluationRunService.get_run(run_id=source.run_id))
    if original is None:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_VALIDATION_COVERAGE_INCOMPLETE,
            "Validation must cover the full original question set under the original judge settings",
        )
    if not run.source_evaluation:
        raise ApiError(
            409, ErrorCode.AGENT_LAB_VALIDATION_PROVENANCE_MISSING, "Question-set check has no Lab provenance"
        )
    link = EvaluationLabRunLink.model_validate(run.source_evaluation)
    if link.validation_question_set_ids is None:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_HELD_OUT_VALIDATION_REQUIRED,
            "Validate on held-out question sets before promoting an improved agent",
        )
    original_questions = {tuple(turn["question"] for turn in question.turns) for question in original.questions}
    if any(tuple(turn["question"] for turn in question.turns) in original_questions for question in run.questions):
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_HELD_OUT_VALIDATION_REQUIRED,
            "Validation questions must be held out from the original evaluation",
        )
    if (
        link.run_id != source.run_id
        or link.attempt_id != source.attempt_id
        or run.question_set_ids != link.validation_question_set_ids
        or bool(set(link.validation_question_set_ids) & set(original.question_set_ids))
        or run.judge_model_id != source.judge_model_id
        or run.judge_reasoning != source.judge_reasoning.model_dump(mode="json")
        or run.judge_request_overrides != {"max_tokens": source.judge_max_tokens}
    ):
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_VALIDATION_COVERAGE_INCOMPLETE,
            "Validation must cover the full original question set under the original judge settings",
        )
    selected_model, selected_reasoning, selected_overrides = await _selected_configuration(
        conversation.id,
        candidate_id,
        evaluation_run_id,
        cast(int, candidate_position),
        overrides,
        source.source_config_fingerprint,
    )
    _require_paired_improvement(run, link, cast(int, candidate_position), source)
    if not explicit_selection and (selected_model, selected_reasoning) != (model, reasoning):
        raise ApiError(
            409, ErrorCode.AGENT_LAB_MODEL_SETTINGS_REQUIRED, "Select the evaluated model configuration explicitly"
        )
    evals.require_recorded_model_in_catalog(selected_model)
    return ValidatedLabWinner(
        promotion.evaluated_agent_runtime(selected_model, selected_reasoning, selected_overrides),
        selected_overrides,
        run,
        cast(int, candidate_position),
        cast(int, link.baseline_candidate_position),
        link.trials_per_question,
    )
