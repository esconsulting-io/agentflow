"""Connect immutable eval attempts to Lab recommendations and validated promotion."""

from decimal import Decimal
import json
from typing import Annotated, Any, Literal, NamedTuple, cast

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError, field_validator, model_validator
from starlette.requests import Request

from app import agent_lab_sessions
from app.api_errors import ApiError
from app.authorization import TENANT_ADMIN, authorize
from app.endpoints import agent_lab as lab, evals
from app.endpoints.execution_principal import get_execution_principal
from app.endpoints.shared import AgentRuntimeOverrides, BaseAgentRequest
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.database.base import AGENT_TEXT_PART_TYPE, is_user_visible_part
from framework.database.connection import get_database
from framework.error_codes import ErrorCode
from framework.evals.datasets import EvaluationQuestionInput
from framework.evals.judge_contract import EvaluationJudgeContract
from framework.evals.run_requests import EvaluationCandidateCreateRequest, EvaluationJudgeCreateRequest
from framework.llm.llm_config import merge_inherited_llm_config
from framework.llm.reasoning import (
    ReasoningConfig,
    configured_llm_reasoning,
)
from framework.models.agent_lab_recommendations import AgentLabEffectiveConfig
from framework.models.evaluation_configuration import EvaluationAgentConfiguration
from framework.models.evaluation_lab import EvaluationLabRunLink, EvaluationLabSource
from framework.services.conversation_service import ConversationService
from framework.services.conversation_trace_service import get_conversation_trace
from framework.services.evaluation_config_integrity import configuration_fingerprint, require_configuration_fingerprint
from framework.services.evaluation_run_service import EvaluationModelConfig, EvaluationRunService
from framework.services.llm_parameter_receipts import get_parameters, response_format_digest

router = APIRouter(tags=["Agent Lab evaluations"])


class LabEvaluationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_ids: list[StrictStr] = Field(min_length=1, max_length=5)
    scope: Literal["attempt", "question_set"]
    max_cost_usd: StrictStr = Field(pattern=r"^(0|[1-9][0-9]{0,6})(\.[0-9]{1,8})?$")
    validation_question_set_ids: list[StrictStr] | None = Field(default=None, min_length=1, max_length=20)
    evaluation_run_id: StrictStr | None = Field(default=None, min_length=1, max_length=255)
    candidate_position: int | None = Field(default=None, strict=True, ge=0)
    trials_per_question: int = Field(default=1, strict=True, ge=1, le=5)

    @field_validator("candidate_ids")
    @classmethod
    def exact_candidates(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)) or any(not v or v != v.strip() for v in value):
            raise ValueError("Select distinct, non-empty candidate IDs")
        return value

    @model_validator(mode="after")
    def validation_selection(self) -> "LabEvaluationRequest":
        if self.validation_question_set_ids is not None:
            if self.scope != "question_set" or len(self.candidate_ids) != 1:
                raise ValueError("Choose one candidate for validation on another question set")
            self.exact_candidates(self.validation_question_set_ids)
        if (self.evaluation_run_id is None) != (self.candidate_position is None):
            raise ValueError("Select both the evaluation run and configuration position")
        if self.evaluation_run_id is not None and len(self.candidate_ids) != 1:
            raise ValueError("Choose one candidate for an evaluated configuration")
        return self

    @field_validator("max_cost_usd")
    @classmethod
    def positive_cap(cls, value: str) -> str:
        if Decimal(value) <= 0:
            raise ValueError("The run cap must be greater than zero")
        return value


async def _snapshot_parameters(
    conversation_id: str,
    call_id: str | None = None,
    *,
    recorded_response_format: dict[str, Any] | None = None,
    preserve_response_format: bool = True,
    expected_model: str | None = None,
) -> dict[str, Any]:
    receipts = await get_parameters(conversation_id, call_id)
    if receipts and all(receipt is not None for receipt in receipts):
        values = []
        for receipt in receipts:
            assert receipt is not None
            if expected_model is not None and receipt.model_id != expected_model:
                raise ApiError(
                    409,
                    ErrorCode.AGENT_LAB_BASELINE_MODEL_MISMATCH,
                    "The retained provider model differs from the evaluation; run a new baseline",
                )
            value = receipt.model_dump(
                exclude_none=True, exclude={"model_id", "response_format_type", "response_format_sha256"}
            )
            if preserve_response_format and receipt.response_format_type is not None:
                response_format = (
                    recorded_response_format
                    if receipt.response_format_type == "json_schema"
                    else {"type": receipt.response_format_type}
                )
                if response_format is None or response_format_digest(response_format) != receipt.response_format_sha256:
                    raise ApiError(
                        409,
                        ErrorCode.AGENT_LAB_BASELINE_SNAPSHOT_INCOMPLETE,
                        "The original response schema was not retained; run a new baseline",
                    )
                value["response_format"] = response_format
            values.append(value)
    else:
        # A historical snapshot is real evidence while retained. Missing receipts never imply current defaults.
        trace = await get_conversation_trace(conversation_id)
        calls = [
            call
            for call in trace["calls"]
            if (call_id is None or call.get("call_id") == call_id)
            and isinstance(call.get("usage"), dict)
            and call["usage"].get("success") is True
        ]
        if not calls or any(
            not isinstance(call.get("request_snapshot"), dict)
            or not isinstance(call["request_snapshot"].get("params"), dict)
            for call in calls
        ):
            raise ApiError(
                409,
                ErrorCode.AGENT_LAB_BASELINE_SNAPSHOT_INCOMPLETE,
                "The original request parameters were not retained; run a new baseline",
            )
        snapshots = [call["request_snapshot"]["params"] for call in calls]
        if expected_model is not None and any(item.get("model") != expected_model for item in snapshots):
            raise ApiError(
                409,
                ErrorCode.AGENT_LAB_BASELINE_MODEL_MISMATCH,
                "The retained provider model differs from the evaluation; run a new baseline",
            )
        fields = ("temperature", "max_tokens", "top_p", "frequency_penalty", "presence_penalty", "response_format")
        values = [{key: item[key] for key in fields if item.get(key) is not None} for item in snapshots]
    if len({json.dumps(value, sort_keys=True) for value in values}) != 1 or "max_tokens" not in values[0]:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_BASELINE_SNAPSHOT_INCOMPLETE,
            "The original request settings are missing or ambiguous",
        )
    return values[0]


def _execution_config(source: EvaluationLabSource, response: Any) -> tuple[str, ReasoningConfig, dict[str, Any]]:
    effective = response.effective_config if response.effective_config is not None else AgentLabEffectiveConfig()
    changes = {
        **(response.runtime_overrides.model_dump(exclude_none=True) if response.runtime_overrides is not None else {}),
        **effective.runtime_overrides,
    }
    merged = merge_inherited_llm_config(source.runtime_overrides, changes)
    model = merged.get("model")
    if isinstance(model, str):
        evals.require_recorded_model_in_catalog(model)
    runtime = AgentRuntimeOverrides.model_validate(merged)
    values = runtime.model_dump(mode="json", exclude_none=True)
    reasoning = configured_llm_reasoning(values)
    if runtime.model is None or reasoning is None:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_MODEL_SETTINGS_REQUIRED,
            "The proposed model and reasoning settings must be explicit",
        )
    EvaluationCandidateCreateRequest(model_id=runtime.model, reasoning=reasoning)
    overrides = merge_inherited_llm_config(
        source.request_overrides,
        runtime.model_dump(mode="json", exclude_none=True, exclude={"reasoning"}),
    )
    overrides.pop("model")
    for field in ("selected_tools", "skills", "artifacts", "prompt_blocks", "prompt_block_removals"):
        value = getattr(effective, field)
        if value is not None:
            overrides[field] = (
                [*source.request_overrides.get(field, []), *value]
                if field in {"prompt_blocks", "prompt_block_removals"}
                else value
            )
    # Validate the exact dispatch shape before persisting a queued attempt.
    BaseAgentRequest.model_validate(
        {
            **overrides,
            "message": "validation",
            "message_id": "validation",
            "model": runtime.model,
            "reasoning": reasoning,
        }
    )
    return runtime.model, reasoning, overrides


@router.post("/evals/runs/{run_id}/attempts/{attempt_id}/lab", response_model=lab.AgentLabSession, status_code=201)
async def improve_evaluation_in_lab(
    run_id: str,
    attempt_id: str,
    current_user: Annotated[
        AuthenticatedPrincipal,
        authorize(
            TENANT_ADMIN,
            detail="Tenant admin permission required to improve in Lab",
            principal=Depends(get_current_principal),
        ),
    ],
) -> lab.AgentLabSession:
    run = await evals.require_tenant_evaluation_run(run_id, current_user)
    if run.agent_configuration is not None and run.agent_configuration.get("skill_preview") is not None:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_SKILL_SAVE_REQUIRED,
            "Save the skill from its draft before improving this agent in Lab",
        )
    match = next(((q, a) for q in run.questions for a in q.candidate_attempts if a.id == attempt_id), None)
    if match is None:
        raise ApiError(404, ErrorCode.EVALUATION_ATTEMPT_NOT_FOUND, "Evaluation attempt not found")
    question, attempt = match
    if attempt.status != "completed" or not attempt.conversation_id:
        raise ApiError(
            409, ErrorCode.AGENT_LAB_RESPONSE_NOT_COMPLETED, "Improve in Lab requires a completed candidate response"
        )
    try:
        EvaluationQuestionInput(
            turns=question.turns,
            scenario_id=question.scenario_id,
            eval_environment=question.eval_environment,
            tool_mocks=question.tool_mocks,
            tool_effects_mode=question.tool_effects_mode,
        )
    except ValidationError as exc:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_BASELINE_QUESTIONS_INVALID,
            "Historical questions do not meet the current evaluation contract; create a new question set.",
        ) from exc
    parts = await ConversationService.get_conversation_parts(attempt.conversation_id, limit=None)
    assistants = [
        p
        for p in parts
        if p.part_type == AGENT_TEXT_PART_TYPE and p.parent_call_id is None and p.status == "completed" and p.content
    ]
    if not assistants:
        raise ApiError(
            409, ErrorCode.AGENT_LAB_SOURCE_RESPONSE_UNAVAILABLE, "The original assistant response is unavailable"
        )
    assistant = assistants[-1]
    user = next(
        (
            part
            for part in reversed(parts)
            if part.part_type == "user"
            and part.seq < assistant.seq
            and is_user_visible_part(
                part.part_type, parent_call_id=part.parent_call_id, extra_metadata=part.extra_metadata
            )
        ),
        None,
    )
    if user is None:
        raise ApiError(409, ErrorCode.AGENT_LAB_SOURCE_PROMPT_UNAVAILABLE, "The original user message is unavailable")
    judge = max(attempt.judge_attempts, key=lambda j: j.attempt_number, default=None)
    if judge is None or not judge.conversation_id:
        raise ApiError(
            409, ErrorCode.AGENT_LAB_BASELINE_JUDGE_REQUEST_UNAVAILABLE, "The original judge request is unavailable"
        )
    saved_configuration = getattr(run, "agent_configuration", None)
    saved_response_format = (attempt.request_overrides or {}).get("response_format")
    if saved_response_format is None and saved_configuration is not None:
        definition = EvaluationAgentConfiguration.model_validate(saved_configuration).definition
        saved_agent = next((row for row in definition["agents"] if row["id"] == attempt.agent_id), None)
        if saved_agent is not None and isinstance(saved_agent.get("llm_config"), dict):
            saved_response_format = saved_agent["llm_config"].get("response_format")
    runtime = {
        **{
            key: value
            for key, value in (attempt.request_overrides or {}).items()
            if key in AgentRuntimeOverrides.model_fields
        },
        **await _snapshot_parameters(
            attempt.conversation_id,
            assistant.call_id,
            recorded_response_format=saved_response_format,
            expected_model=attempt.model_id,
        ),
        "model": attempt.model_id,
        "reasoning": attempt.reasoning,
    }
    evals.require_recorded_model_in_catalog(attempt.model_id)
    try:
        runtime_overrides = AgentRuntimeOverrides.model_validate(runtime)
    except ValidationError as exc:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_BASELINE_SETTINGS_INVALID,
            "The retained parameters no longer meet the current contract; run a new baseline",
        ) from exc
    runtime_payload = runtime_overrides.model_dump(mode="json", exclude_unset=True)
    judge_parameters = await _snapshot_parameters(
        judge.conversation_id, preserve_response_format=False, expected_model=judge.model_id
    )
    fingerprint = await configuration_fingerprint(attempt.agent_id, current_user.user_id)
    if saved_configuration is not None:
        saved = EvaluationAgentConfiguration.model_validate(saved_configuration)
        if saved.agent_id != attempt.agent_id:
            raise ApiError(
                409,
                ErrorCode.AGENT_LAB_SOURCE_AGENT_CHANGED,
                "The agent changed since this run; run a new baseline before improving it",
            )
        try:
            await require_configuration_fingerprint(
                attempt.agent_id, current_user.user_id, saved.fingerprint, snapshot=True
            )
        except ValueError as exc:
            raise ApiError(
                409,
                ErrorCode.AGENT_LAB_SOURCE_AGENT_CHANGED,
                "The agent changed since this run; run a new baseline before improving it",
            ) from exc
    source = EvaluationLabSource(
        run_id=run.id,
        attempt_id=attempt.id,
        question_id=question.id,
        turns=question.turns,
        eval_environment=question.eval_environment,
        tool_mocks=question.tool_mocks,
        tool_effects_mode=question.tool_effects_mode,
        judge_model_id=judge.model_id,
        judge_reasoning=judge.reasoning,
        judge_max_tokens=judge_parameters["max_tokens"],
        judge_contract=judge.judge_contract,
        runtime_overrides=runtime_payload,
        request_overrides=attempt.request_overrides or {},
        verdict=judge.verdict,
        source_config_fingerprint=fingerprint,
        baseline_configuration_verified=saved_configuration is not None,
    )
    return await lab.start_agent_lab_session(
        request=lab.AgentLabCreateSessionRequest(
            title="Improve evaluation",
            candidate_ids=[attempt.agent_id],
            seed=lab.AgentLabSeedRequest(
                source_conversation_id=attempt.conversation_id,
                source_assistant_part_id=assistant.id,
                source_user_part_id=user.id,
                source_agent_id=attempt.agent_id,
            ),
        ),
        current_user=current_user,
        evaluation_source=source,
    )


@router.post(
    "/agent-lab/sessions/{session_id}/evaluations", response_model=evals.EvaluationRunResponse, status_code=202
)
async def evaluate_lab_configurations(
    session_id: str,
    request: LabEvaluationRequest,
    http_request: Request,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
    current_user: Annotated[
        AuthenticatedPrincipal,
        authorize(
            TENANT_ADMIN,
            detail="Tenant admin permission required to evaluate Lab configurations",
            principal=Depends(get_current_principal),
        ),
    ],
) -> evals.EvaluationRunResponse:
    principal = await get_execution_principal(http_request, current_user)
    conversation = await lab._require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    await agent_lab_sessions.require_writable_agent_lab_session(conversation)
    payload = agent_lab_sessions.agent_lab_payload(conversation)
    if "evaluation_source" not in payload:
        raise ApiError(
            409, ErrorCode.AGENT_LAB_EVALUATION_ORIGIN_REQUIRED, "This Lab session did not originate from an evaluation"
        )
    source = EvaluationLabSource.model_validate(payload["evaluation_source"])
    await agent_lab_sessions.require_source_unchanged(
        source, payload["source_seed"]["source_agent_id"], current_user.user_id
    )
    original = await evals.require_tenant_evaluation_run(source.run_id, current_user)
    candidates = {c.id: c for c in agent_lab_sessions.stored_candidates(conversation)}
    message_parts = await lab._session_message_parts_for_mutation(session_id)
    if not message_parts:
        raise ApiError(
            409, ErrorCode.AGENT_LAB_SOURCE_RESPONSE_UNAVAILABLE, "The preserved original response is unavailable"
        )
    responses = {r.candidate_id: r for r in agent_lab_sessions.stored_message_responses(message_parts[0])}
    draft_numbers = {
        candidate.id: position
        for position, candidate in enumerate(
            (c for c in candidates.values() if c.id in responses and not responses[c.id].observed), start=1
        )
    }
    models = []
    db = await get_database()
    resolution_context = await lab._load_agent_lab_resolution_context(db, payload["source_seed"]["source_agent_id"])
    for candidate_id in request.candidate_ids:
        candidate, response = candidates.get(candidate_id), responses.get(candidate_id)
        if candidate is None or response is None or response.observed:
            raise ApiError(
                422,
                ErrorCode.AGENT_LAB_PROPOSED_CANDIDATE_REQUIRED,
                "Select a proposed configuration, not the preserved original",
            )
        if candidate.agent_id != payload["source_seed"]["source_agent_id"]:
            raise ApiError(
                422,
                ErrorCode.AGENT_LAB_EVALUATION_AGENT_MISMATCH,
                "Eval improvements must use configurations of the original agent",
            )
        if response.effective_config is not None:
            resolved = await lab._resolve_agent_lab_effective_config(
                response.effective_config,
                db=db,
                agent_id=candidate.agent_id,
                tenant_id=current_user.tenant_name,
                runtime_defaults=source.runtime_overrides,
                context=resolution_context,
                principal=principal,
            )
            response = response.model_copy(update={"effective_config": resolved})
        try:
            model, reasoning, overrides = _execution_config(source, response)
        except ValidationError as exc:
            raise ApiError(
                422, ErrorCode.AGENT_LAB_RUNTIME_SETTINGS_INVALID, "The proposed execution settings are invalid"
            ) from exc
        if request.evaluation_run_id is not None:
            model, reasoning, overrides = await _selected_configuration(
                conversation.id,
                candidate_id,
                request.evaluation_run_id,
                cast(int, request.candidate_position),
                overrides,
                source.source_config_fingerprint,
            )
        models.append(
            EvaluationModelConfig(
                model_id=model,
                reasoning=reasoning,
                request_overrides=overrides,
                label=f"Draft {draft_numbers[candidate_id]}",
            )
        )
    # Run the preserved source configuration alongside drafts on the same questions,
    # environment and judge. Historical baseline scores are not a paired comparison.
    baseline_model, baseline_reasoning, baseline_overrides = _execution_config(
        source, lab.AgentLabStoredMessageResponse(candidate_id="baseline", message_id="baseline")
    )
    baseline_position = len(models)
    models.append(
        EvaluationModelConfig(
            model_id=baseline_model,
            reasoning=baseline_reasoning,
            request_overrides=baseline_overrides,
            label="Baseline",
        )
    )
    if request.validation_question_set_ids is not None and set(request.validation_question_set_ids) & set(
        original.question_set_ids
    ):
        raise ApiError(
            422,
            ErrorCode.AGENT_LAB_VALIDATION_QUESTION_SETS_DUPLICATED,
            "Choose different question sets for this validation",
        )
    questions = [q for q in original.questions if request.scope == "question_set" or q.id == source.question_id]
    if not questions:
        raise ApiError(
            409, ErrorCode.AGENT_LAB_BASELINE_QUESTION_UNAVAILABLE, "The original evaluation question is unavailable"
        )
    if request.scope == "question_set" and original.source_evaluation is not None:
        previous_trials = EvaluationLabRunLink.model_validate(original.source_evaluation).trials_per_question
        if previous_trials > 1:
            identities = [
                (q.turns, q.scenario_id, q.eval_environment, q.tool_mocks, q.tool_effects_mode) for q in questions
            ]
            if len(questions) % previous_trials or any(
                any(identity != group[0] for identity in group)
                for first in range(0, len(questions), previous_trials)
                if (group := identities[first : first + previous_trials])
            ):
                raise ApiError(
                    409,
                    ErrorCode.AGENT_LAB_BASELINE_LAYOUT_INVALID,
                    "The original repeated-question layout is inconsistent",
                )
            questions = questions[::previous_trials]
    judge_id, judge_config = await evals.evaluation_judge_config(
        EvaluationJudgeCreateRequest(
            model_id=source.judge_model_id,
            reasoning=source.judge_reasoning,
        ),
        principal=principal,
    )
    judge_config = EvaluationModelConfig(
        model_id=judge_config.model_id,
        reasoning=judge_config.reasoning,
        request_overrides={"max_tokens": source.judge_max_tokens},
    )
    await evals.require_runnable_evaluation_models(
        current_user.tenant_name,
        principal=principal,
        candidate_model_ids=[m.model_id for m in models],
        judge_model_ids=[judge_config.model_id],
    )
    link = EvaluationLabRunLink(
        run_id=source.run_id,
        attempt_id=source.attempt_id,
        session_id=session_id,
        candidate_ids=request.candidate_ids,
        scope=request.scope,
        baseline_candidate_position=baseline_position,
        validation_question_set_ids=request.validation_question_set_ids,
        source_config_fingerprint=source.source_config_fingerprint,
        trials_per_question=request.trials_per_question,
    )
    saved_configuration = getattr(original, "agent_configuration", None)
    if saved_configuration is not None:
        saved = EvaluationAgentConfiguration.model_validate(saved_configuration)
        saved_configuration = saved.model_copy(
            update={
                "baseline_run_id": saved.baseline_run_id or original.id,
                "purpose": "validation" if request.validation_question_set_ids is not None else "comparison",
                "source_run_id": request.evaluation_run_id or original.id,
                "source_candidate_position": request.candidate_position,
            }
        ).model_dump(mode="json")
    try:
        run_id = await EvaluationRunService.create_run(
            question_set_ids=request.validation_question_set_ids or original.question_set_ids,
            agent_id=candidates[request.candidate_ids[0]].agent_id,
            candidates=models,
            judge_agent_id=judge_id,
            judge=judge_config,
            execution_principal=principal,
            idempotency_key=idempotency_key,
            max_cost_usd=Decimal(request.max_cost_usd),
            repeat_questions=request.trials_per_question,
            snapshot_questions=None
            if request.validation_question_set_ids is not None
            else [
                EvaluationQuestionInput(
                    turns=q.turns,
                    scenario_id=q.scenario_id,
                    eval_environment=q.eval_environment,
                    tool_mocks=q.tool_mocks,
                    tool_effects_mode=q.tool_effects_mode,
                )
                for q in questions
            ],
            source_evaluation=link.model_dump(
                mode="json",
                exclude_none=True,
                exclude={"trials_per_question"} if request.trials_per_question == 1 else set(),
            ),
            record_agent_configuration=True,
            agent_configuration=saved_configuration,
        )
    except ValueError as exc:
        raise ApiError(422, ErrorCode.AGENT_LAB_EVALUATION_REQUEST_INVALID, str(exc)) from exc
    result = await EvaluationRunService.get_run(run_id=run_id)
    if result is None:
        raise RuntimeError("Queued evaluation run is unavailable")
    return await evals.evaluation_run_response(result)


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
        attempt = max(
            (a for a in question.candidate_attempts if a.candidate_position == position),
            key=lambda a: a.attempt_number,
            default=None,
        )
        if attempt is None or attempt.status != "completed" or attempt.request_overrides != expected_overrides:
            raise ApiError(
                409,
                ErrorCode.AGENT_LAB_VALIDATION_INCOMPLETE,
                "The selected configuration changed or did not complete its question-set check",
            )
        judge = max(attempt.judge_attempts, key=lambda j: j.attempt_number, default=None)
        if judge is None or judge.status != "completed" or judge.verdict is None:
            raise ApiError(409, ErrorCode.AGENT_LAB_VALIDATION_INCOMPLETE, "Every selected answer must have a verdict")
        signature = (attempt.model_id, attempt.reasoning, attempt.request_overrides)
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
        source, lab.AgentLabStoredMessageResponse(candidate_id="baseline", message_id="baseline")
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
            attempt = max(
                (attempt for attempt in question.candidate_attempts if attempt.candidate_position == slot),
                key=lambda attempt: attempt.attempt_number,
                default=None,
            )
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
            judge = max(attempt.judge_attempts, key=lambda judge: judge.attempt_number, default=None)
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
    await agent_lab_sessions.require_source_unchanged(source, candidate.agent_id, conversation.owner_user_id)
    model, reasoning, overrides = _execution_config(source, response)
    explicit_selection = evaluation_run_id is not None
    if evaluation_run_id is None:
        references = await EvaluationRunService.list_lab_evaluations(session_id=conversation.id)
        reference = next(
            (r for r in reversed(references) if r.scope == "question_set" and candidate_id in r.candidate_ids), None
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
    if original is not None:
        original_questions = {tuple(turn["question"] for turn in question.turns) for question in original.questions}
        if any(tuple(turn["question"] for turn in question.turns) in original_questions for question in run.questions):
            raise ApiError(
                409,
                ErrorCode.AGENT_LAB_HELD_OUT_VALIDATION_REQUIRED,
                "Validation questions must be held out from the original evaluation",
            )

    def question_settings(question: Any) -> tuple[Any, ...]:
        return (
            question.turns,
            question.scenario_id,
            question.eval_environment,
            question.tool_mocks,
            question.tool_effects_mode,
        )

    if (
        original is None
        or link.run_id != source.run_id
        or link.attempt_id != source.attempt_id
        or (
            link.validation_question_set_ids is None
            and [question_settings(q) for q in run.questions] != [question_settings(q) for q in original.questions]
        )
        or (
            link.validation_question_set_ids is not None
            and (
                run.question_set_ids != link.validation_question_set_ids
                or bool(set(link.validation_question_set_ids) & set(original.question_set_ids))
            )
        )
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
        lab._evaluated_agent_runtime(selected_model, selected_reasoning, selected_overrides),
        run,
        cast(int, candidate_position),
        cast(int, link.baseline_candidate_position),
        link.trials_per_question,
    )
