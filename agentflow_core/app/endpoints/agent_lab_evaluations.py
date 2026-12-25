"""Connect immutable eval attempts to Lab recommendations and validated promotion."""

from decimal import Decimal
import json
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, Header
from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError, field_validator, model_validator
from starlette.requests import Request

from agentflow_core.app import agent_lab_sessions
from agentflow_core.app.agent_lab_winner import _execution_config, _selected_configuration
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import AGENT_AUTHOR, authorize
from agentflow_core.app.candidate_config import load_candidate_resolution_context, resolve_candidate_overrides
from agentflow_core.app.candidate_setup import require_current_setup
from agentflow_core.app.conversations.conversation_trace_service import get_conversation_trace
from agentflow_core.app.endpoints import agent_lab as lab, agent_lab_session_state, eval_run_responses, evals
from agentflow_core.app.endpoints.agent_assignment_routes import load_configurable_agent_config
from agentflow_core.app.endpoints.execution_principal import get_execution_principal
from agentflow_core.app.endpoints.shared import AgentRuntimeOverrides
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.catalog.evaluation_config_integrity import (
    configuration_fingerprint,
    require_configuration_fingerprint,
)
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.base import AGENT_TEXT_PART_TYPE, is_user_visible_part
from agentflow_core.database.connection import get_database
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.datasets import EvaluationQuestionInput
from agentflow_core.evals.evaluation_lab import EvaluationLabRunLink, EvaluationLabSource
from agentflow_core.evals.run_models import EvaluationModelConfig
from agentflow_core.evals.run_requests import EvaluationJudgeCreateRequest
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.llm_parameter_receipts import get_parameters
from agentflow_core.model_requests.parameters import response_format_digest
from agentflow_core.models.candidate_config_overrides import (
    candidate_resource_overrides,
    recorded_setup,
    request_settings,
)
from agentflow_core.models.evaluation_configuration import EvaluationAgentConfiguration
from agentflow_core.utils.invariants import present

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
        trace = await get_conversation_trace(conversation_id, call_ids=[call_id] if call_id is not None else None)
        calls = [
            call
            for call in trace["calls"]
            if (call_id is None or call.get("call_id") == call_id)
            and isinstance(call.get("usage"), dict)
            and call["usage"].get("success") is True
        ]
        if not calls or any(not isinstance(call.get("request_snapshot_metadata"), dict) for call in calls):
            raise ApiError(
                409,
                ErrorCode.AGENT_LAB_BASELINE_SNAPSHOT_INCOMPLETE,
                "The original request parameters were not retained; run a new baseline",
            )
        snapshots = [call["request_snapshot_metadata"]["params"] for call in calls]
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


@router.post(
    "/evals/runs/{run_id}/attempts/{attempt_id}/lab",
    response_model=agent_lab_session_state.AgentLabSession,
    status_code=201,
)
async def improve_evaluation_in_lab(
    run_id: str,
    attempt_id: str,
    current_user: Annotated[
        AuthenticatedPrincipal,
        authorize(
            AGENT_AUTHOR,
            detail="A signed-in user is required to improve in Lab",
            principal=Depends(get_current_principal),
        ),
    ],
) -> agent_lab_session_state.AgentLabSession:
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
    setup = await require_current_setup(
        recorded_setup(attempt.request_overrides),
        candidate_resource_overrides(request_settings(attempt.request_overrides)),
        agent_id=attempt.agent_id,
        principal=current_user,
        location="the candidate's setup",
        saved_on="source",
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
    saved_configuration = run.agent_configuration
    saved_response_format = request_settings(attempt.request_overrides).get("response_format")
    if saved_response_format is None and saved_configuration is not None:
        definition = EvaluationAgentConfiguration.model_validate(saved_configuration).definition
        saved_agent = next((row for row in definition["agents"] if row["id"] == attempt.agent_id), None)
        if saved_agent is not None and isinstance(saved_agent.get("llm_config"), dict):
            saved_response_format = saved_agent["llm_config"].get("response_format")
    runtime = {
        **{
            key: value
            for key, value in request_settings(attempt.request_overrides).items()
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
        try:
            if saved.agent_id != attempt.agent_id:
                raise ValueError("The run recorded another agent's configuration")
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
        request_overrides=request_settings(attempt.request_overrides),
        verdict=judge.verdict,
        source_config_fingerprint=fingerprint,
        baseline_configuration_verified=saved_configuration is not None,
        setup=None if setup is None else setup.recorded,
    )
    return await lab.start_agent_lab_session(
        request=agent_lab_session_state.AgentLabCreateSessionRequest(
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
    "/agent-lab/sessions/{session_id}/evaluations",
    response_model=eval_run_responses.EvaluationRunResponse,
    status_code=202,
)
async def evaluate_lab_configurations(
    session_id: str,
    request: LabEvaluationRequest,
    http_request: Request,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
    current_user: Annotated[
        AuthenticatedPrincipal,
        # The session's source agent must also be the caller's own, or the caller an admin.
        authorize(
            AGENT_AUTHOR,
            detail="A signed-in user is required to evaluate Lab configurations",
            principal=Depends(get_current_principal),
        ),
    ],
) -> eval_run_responses.EvaluationRunResponse:
    principal = await get_execution_principal(http_request, current_user)
    conversation = await agent_lab_session_state.require_agent_lab_session(
        session_id, current_user.user_id, access_level="editor"
    )
    await agent_lab_sessions.require_writable_agent_lab_session(conversation)
    payload = agent_lab_sessions.agent_lab_payload(conversation)
    if "evaluation_source" not in payload:
        raise ApiError(
            409, ErrorCode.AGENT_LAB_EVALUATION_ORIGIN_REQUIRED, "This Lab session did not originate from an evaluation"
        )
    source = EvaluationLabSource.model_validate(payload["evaluation_source"])
    source_agent_id = payload["source_seed"]["source_agent_id"]
    await load_configurable_agent_config(source_agent_id, current_user)
    await agent_lab_sessions.require_source_unchanged(
        source, source_agent_id, present(conversation.owner_user_id, "an Agent Lab session belongs to its creator")
    )
    original = await evals.require_tenant_evaluation_run(source.run_id, current_user)
    candidates = {c.id: c for c in agent_lab_sessions.stored_candidates(conversation)}
    models = await _draft_evaluation_models(
        session_id=session_id,
        candidates=candidates,
        payload=payload,
        request=request,
        current_user=current_user,
        source=source,
        principal=principal,
        conversation=conversation,
    )
    # Run the preserved source configuration alongside drafts on the same questions,
    # environment and judge. Historical baseline scores are not a paired comparison.
    baseline_model, baseline_reasoning, baseline_overrides = _execution_config(
        source,
        agent_lab_sessions.AgentLabStoredMessageResponse(
            candidate_id="baseline", message_id="baseline", setup=source.setup
        ),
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
    questions = _baseline_questions(request, original, source)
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
    saved_configuration = original.agent_configuration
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
    return await eval_run_responses.evaluation_run_response(result)


async def _draft_evaluation_models(
    *,
    session_id: str,
    candidates,
    payload,
    request: LabEvaluationRequest,
    current_user: AuthenticatedPrincipal,
    source,
    principal,
    conversation,
) -> list[EvaluationModelConfig]:
    message_parts = await agent_lab_session_state._session_message_parts_for_mutation(session_id)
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
    resolution_context = await load_candidate_resolution_context(db, payload["source_seed"]["source_agent_id"])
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
            resolved = await resolve_candidate_overrides(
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
    return models


def _baseline_questions(request: LabEvaluationRequest, original, source):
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
    return questions
