"""Connect immutable eval attempts to Lab recommendations and validated promotion."""

from decimal import Decimal
import json
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict, Field, StrictStr, ValidationError, field_validator, model_validator
from starlette.requests import Request

from app.endpoints import agent_lab as lab, evals
from app.endpoints.execution_principal import get_execution_principal
from app.endpoints.principal_guards import require_tenant_admin_principal
from app.endpoints.shared import AgentRuntimeOverrides, BaseAgentRequest
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal
from framework.database.base import AGENT_TEXT_PART_TYPE
from framework.database.connection import get_database
from framework.evals.datasets import EvaluationQuestionInput
from framework.llm.model_registry import ReasoningConfig, configured_llm_reasoning
from framework.models.agent_lab_recommendations import AgentLabEffectiveConfig
from framework.models.evaluation_lab import EvaluationLabRunLink, EvaluationLabSource
from framework.services.conversation_service import ConversationService
from framework.services.conversation_trace_service import get_conversation_trace
from framework.services.evaluation_run_service import EvaluationModelConfig, EvaluationRunService

router = APIRouter(tags=["Agent Lab evaluations"])


class LabEvaluationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_ids: list[StrictStr] = Field(min_length=1, max_length=2)
    scope: Literal["attempt", "question_set"]
    max_cost_usd: StrictStr = Field(pattern=r"^(0|[1-9][0-9]{0,6})(\.[0-9]{1,8})?$")

    @field_validator("candidate_ids")
    @classmethod
    def exact_candidates(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)) or any(not v or v != v.strip() for v in value):
            raise ValueError("Select distinct, non-empty candidate IDs")
        return value

    @model_validator(mode="after")
    def one_winner(self) -> "LabEvaluationRequest":
        if self.scope == "question_set" and len(self.candidate_ids) != 1:
            raise ValueError("Choose one winner for question-set validation")
        return self

    @field_validator("max_cost_usd")
    @classmethod
    def positive_cap(cls, value: str) -> str:
        if Decimal(value) <= 0:
            raise ValueError("The run cap must be greater than zero")
        return value


async def _snapshot_parameters(conversation_id: str, call_id: str | None = None) -> dict[str, Any]:
    trace = await get_conversation_trace(conversation_id)
    snapshots = [
        call["request_snapshot"]["params"]
        for call in trace["calls"]
        if (call_id is None or call.get("call_id") == call_id)
        and isinstance(call.get("request_snapshot"), dict)
        and isinstance(call["request_snapshot"].get("params"), dict)
    ]
    if not snapshots:
        raise HTTPException(409, "The original request snapshot is unavailable; its settings cannot be reproduced")
    # All root calls must agree on the settings that this experiment preserves.
    fields = ("temperature", "max_tokens", "top_p", "frequency_penalty", "presence_penalty", "response_format")
    values = [{key: item[key] for key in fields if item.get(key) is not None} for item in snapshots]
    if len({json.dumps(value, sort_keys=True) for value in values}) != 1 or "max_tokens" not in values[0]:
        raise HTTPException(409, "The original request settings are missing or ambiguous")
    return values[0]


def _execution_config(source: EvaluationLabSource, response: Any) -> tuple[str, ReasoningConfig, dict[str, Any]]:
    effective = response.effective_config if response.effective_config is not None else AgentLabEffectiveConfig()
    changes = {
        **(response.runtime_overrides.model_dump(exclude_none=True) if response.runtime_overrides is not None else {}),
        **effective.runtime_overrides,
    }
    baseline = dict(source.runtime_overrides)
    # This is the existing public reasoning_effort contract, resolved at its owner.
    if changes.get("reasoning_effort") is not None:
        baseline.pop("reasoning", None)
    runtime = AgentRuntimeOverrides.model_validate({**baseline, **changes})
    values = runtime.model_dump(mode="json", exclude_none=True)
    reasoning = configured_llm_reasoning(values)
    if runtime.model is None or reasoning is None:
        raise HTTPException(409, "The proposed model and reasoning settings must be explicit")
    evals.EvaluationCandidateCreateRequest(model_id=runtime.model, reasoning=reasoning)
    overrides = runtime.model_dump(mode="json", exclude_none=True, exclude={"model", "reasoning", "reasoning_effort"})
    for field in ("selected_tools", "skills", "artifacts", "prompt_blocks", "prompt_block_removals"):
        value = getattr(effective, field)
        if value is not None:
            overrides[field] = value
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
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
) -> lab.AgentLabSession:
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required to improve in Lab")
    run = await evals.require_tenant_evaluation_run(run_id, current_user)
    match = next(((q, a) for q in run.questions for a in q.candidate_attempts if a.id == attempt_id), None)
    if match is None:
        raise HTTPException(404, "Evaluation attempt not found")
    question, attempt = match
    if attempt.status != "completed" or not attempt.conversation_id:
        raise HTTPException(409, "Improve in Lab requires a completed candidate response")
    parts = await ConversationService.get_conversation_parts(attempt.conversation_id, limit=None)
    assistants = [
        p
        for p in parts
        if p.part_type == AGENT_TEXT_PART_TYPE and p.parent_call_id is None and p.status == "completed" and p.content
    ]
    if not assistants:
        raise HTTPException(409, "The original assistant response is unavailable")
    assistant = assistants[-1]
    users = [p for p in parts if p.part_type == "user" and p.seq < assistant.seq]
    if not users:
        raise HTTPException(409, "The original user message is unavailable")
    judge = max(attempt.judge_attempts, key=lambda j: j.attempt_number, default=None)
    if judge is None or not judge.conversation_id:
        raise HTTPException(409, "The original judge request is unavailable")
    runtime = {
        **await _snapshot_parameters(attempt.conversation_id, assistant.call_id),
        "model": attempt.model_id,
        "reasoning": attempt.reasoning,
    }
    judge_parameters = await _snapshot_parameters(judge.conversation_id)
    source = EvaluationLabSource(
        run_id=run.id,
        attempt_id=attempt.id,
        question_id=question.id,
        turns=question.turns,
        eval_environment=question.eval_environment,
        tool_mocks=question.tool_mocks,
        judge_model_id=judge.model_id,
        judge_reasoning=judge.reasoning,
        judge_max_tokens=judge_parameters["max_tokens"],
        runtime_overrides=runtime,
        verdict=judge.verdict,
    )
    session = await lab.create_agent_lab_session(
        request=lab.AgentLabCreateSessionRequest(
            title="Improve evaluation",
            candidate_ids=[attempt.agent_id],
            seed=lab.AgentLabSeedRequest(
                source_conversation_id=attempt.conversation_id,
                source_assistant_part_id=assistant.id,
                source_user_part_id=users[-1].id,
                source_agent_id=attempt.agent_id,
            ),
        ),
        current_user=current_user,
    )
    conversation = await lab._require_agent_lab_session(session.id, current_user.user_id, access_level="editor")
    payload = lab._agent_lab_payload(conversation)
    candidates = lab._stored_candidates(conversation)
    candidates = [
        c.model_copy(update={"runtime_overrides": AgentRuntimeOverrides.model_validate(runtime)}) for c in candidates
    ]
    seed = {**payload["source_seed"], "source_runtime_defaults": runtime}
    await ConversationService.update_conversation(
        session.id,
        metadata={
            **conversation.metadata,
            lab.AGENT_LAB_METADATA_KEY: {
                **payload,
                "source_seed": seed,
                "evaluation_source": source.model_dump(mode="json"),
                lab.AGENT_LAB_CANDIDATES_KEY: [lab._stored_candidate_payload(c) for c in candidates],
            },
        },
    )
    message_parts = await lab._session_message_parts_for_mutation(session.id)
    responses = lab._stored_message_responses(message_parts[0])
    await lab._replace_seeded_message_responses(
        message_parts,
        [
            r.model_copy(
                update={
                    "runtime_overrides": AgentRuntimeOverrides.model_validate(runtime),
                }
            )
            for r in responses
        ],
    )
    return await lab.get_agent_lab_session(session_id=session.id, current_user=current_user)


@router.post(
    "/agent-lab/sessions/{session_id}/evaluations", response_model=evals.EvaluationRunResponse, status_code=202
)
async def evaluate_lab_configurations(
    session_id: str,
    request: LabEvaluationRequest,
    http_request: Request,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
) -> evals.EvaluationRunResponse:
    evals._require_evaluation_budget_enforcement()
    await require_tenant_admin_principal(
        current_user, detail="Tenant admin permission required to evaluate Lab configurations"
    )
    conversation = await lab._require_agent_lab_session(session_id, current_user.user_id, access_level="editor")
    await lab._require_writable_agent_lab_session(conversation)
    payload = lab._agent_lab_payload(conversation)
    if "evaluation_source" not in payload:
        raise HTTPException(409, "This Lab session did not originate from an evaluation")
    source = EvaluationLabSource.model_validate(payload["evaluation_source"])
    original = await evals.require_tenant_evaluation_run(source.run_id, current_user)
    candidates = {c.id: c for c in lab._stored_candidates(conversation)}
    message_parts = await lab._session_message_parts_for_mutation(session_id)
    if not message_parts:
        raise HTTPException(409, "The preserved original response is unavailable")
    responses = {r.candidate_id: r for r in lab._stored_message_responses(message_parts[0])}
    proposal_titles = {
        p.approved_candidate_id: p.proposal.title
        for p in lab.agent_lab_auto_state(conversation).proposals
        if p.approved_candidate_id is not None
    }
    models = []
    db = await get_database()
    for position, candidate_id in enumerate(request.candidate_ids, start=1):
        candidate, response = candidates.get(candidate_id), responses.get(candidate_id)
        if candidate is None or response is None or response.observed:
            raise HTTPException(422, "Select a proposed configuration, not the preserved original")
        if candidate.agent_id != payload["source_seed"]["source_agent_id"]:
            raise HTTPException(422, "Eval improvements must use configurations of the original agent")
        if response.effective_config is not None:
            resolved = await lab._resolve_agent_lab_effective_config(
                response.effective_config,
                db=db,
                agent_id=candidate.agent_id,
                tenant_id=current_user.tenant_name,
                runtime_defaults=source.runtime_overrides,
            )
            response = response.model_copy(update={"effective_config": resolved})
        try:
            model, reasoning, overrides = _execution_config(source, response)
        except ValidationError as exc:
            raise HTTPException(422, "The proposed execution settings are invalid") from exc
        models.append(
            EvaluationModelConfig(
                model_id=model,
                reasoning=reasoning,
                request_overrides=overrides,
                label=f"{position}. {proposal_titles.get(candidate_id, candidate.display_name)}",
            )
        )
    questions = [q for q in original.questions if request.scope == "question_set" or q.id == source.question_id]
    if not questions:
        raise HTTPException(409, "The original evaluation question is unavailable")
    judge_id, judge_config = await evals._evaluation_judge_config(
        evals.EvaluationJudgeCreateRequest(
            model_id=source.judge_model_id,
            reasoning=source.judge_reasoning,
        )
    )
    judge_config = EvaluationModelConfig(
        model_id=judge_config.model_id,
        reasoning=judge_config.reasoning,
        request_overrides={"max_tokens": source.judge_max_tokens},
    )
    await evals._require_runnable_evaluation_models(
        current_user.tenant_name,
        candidate_model_ids=[m.model_id for m in models],
        judge_model_ids=[judge_config.model_id],
    )
    principal = await get_execution_principal(http_request, current_user)
    link = EvaluationLabRunLink(
        run_id=source.run_id,
        attempt_id=source.attempt_id,
        session_id=session_id,
        candidate_ids=request.candidate_ids,
        scope=request.scope,
    )
    try:
        run_id = await EvaluationRunService.create_run(
            question_set_ids=original.question_set_ids,
            agent_id=candidates[request.candidate_ids[0]].agent_id,
            candidates=models,
            judge_agent_id=judge_id,
            judge=judge_config,
            execution_principal=principal,
            idempotency_key=idempotency_key,
            max_cost_usd=Decimal(request.max_cost_usd),
            snapshot_questions=[
                EvaluationQuestionInput(
                    turns=q.turns,
                    scenario_id=q.scenario_id,
                    eval_environment=q.eval_environment,
                    tool_mocks=q.tool_mocks,
                )
                for q in questions
            ],
            source_evaluation=link.model_dump(mode="json"),
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    result = await EvaluationRunService.get_run(run_id=run_id)
    if result is None:
        raise RuntimeError("Queued evaluation run is unavailable")
    return await evals._evaluation_run_response(result)


async def require_evaluated_lab_winner(conversation: Any, candidate_id: str, response: Any) -> AgentRuntimeOverrides:
    """A completed, fully judged question-set run must match the configuration being promoted."""
    payload = lab._agent_lab_payload(conversation)
    source = EvaluationLabSource.model_validate(payload["evaluation_source"])
    model, reasoning, overrides = _execution_config(source, response)
    references = await EvaluationRunService.list_lab_evaluations(session_id=conversation.id)
    reference = next(
        (r for r in reversed(references) if r.scope == "question_set" and candidate_id in r.candidate_ids), None
    )
    if reference is None:
        raise HTTPException(409, "Evaluate this configuration on the question set before promoting it")
    run = cast(Any, await EvaluationRunService.get_run(run_id=reference.run_id))
    if run is None or run.status != "completed":
        raise HTTPException(409, "Question-set validation has not completed")
    original = cast(Any, await EvaluationRunService.get_run(run_id=source.run_id))

    def question_settings(question: Any) -> tuple[Any, ...]:
        return question.turns, question.scenario_id, question.eval_environment, question.tool_mocks

    if (
        original is None
        or [question_settings(q) for q in run.questions] != [question_settings(q) for q in original.questions]
        or run.judge_model_id != source.judge_model_id
        or run.judge_reasoning != source.judge_reasoning.model_dump(mode="json")
        or run.judge_request_overrides != {"max_tokens": source.judge_max_tokens}
    ):
        raise HTTPException(
            409, "Validation must cover the full original question set under the original judge settings"
        )
    position = reference.candidate_ids.index(candidate_id)
    if not run.questions:
        raise HTTPException(409, "Question-set validation contains no questions")
    for question in run.questions:
        attempts = [a for a in question.candidate_attempts if a.candidate_position == position]
        attempt = max(attempts, key=lambda a: a.attempt_number, default=None)
        if (
            attempt is None
            or attempt.status != "completed"
            or attempt.model_id != model
            or attempt.reasoning != reasoning.model_dump(mode="json")
            or attempt.request_overrides != overrides
        ):
            raise HTTPException(409, "The proposed configuration changed or did not complete question-set validation")
        judge = max(attempt.judge_attempts, key=lambda j: j.attempt_number, default=None)
        if judge is None or judge.status != "completed" or judge.verdict is None:
            raise HTTPException(409, "Every validation answer must have a verdict before promotion")

    return AgentRuntimeOverrides.model_validate(
        {
            "model": model,
            "reasoning": reasoning,
            **{key: value for key, value in overrides.items() if key in AgentRuntimeOverrides.model_fields},
        }
    )
