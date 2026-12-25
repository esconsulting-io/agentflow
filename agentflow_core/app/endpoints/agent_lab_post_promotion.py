"""Explicit measurement of the persisted agent created from a validated Lab selection."""

from decimal import Decimal
from typing import Annotated, Any, Literal, cast

from fastapi import APIRouter, Depends, Header, Query, Request
from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator

from agentflow_core.agents.agent_lab_source_changes import get_source_change
from agentflow_core.app import agent_lab_sessions
from agentflow_core.app.agent_lab.agent_lab_promotions import load_promotion_evidence
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import AGENT_AUTHOR, authorize
from agentflow_core.app.endpoints import agent_lab_session_state, evals
from agentflow_core.app.endpoints.agent_assignment_routes import load_configurable_agent_config
from agentflow_core.app.endpoints.agent_lab_evaluations import LabEvaluationRequest
from agentflow_core.app.endpoints.execution_principal import get_execution_principal
from agentflow_core.app.middleware.auth import get_current_principal
from agentflow_core.catalog.agent_definition_store import AgentDefinitionStore
from agentflow_core.catalog.evaluation_config_integrity import capture_configuration
from agentflow_core.database.base import ConversationData
from agentflow_core.database.connection import get_database
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.datasets import EvaluationQuestionInput
from agentflow_core.evals.evaluation_lab import AgentLabPromotionEvidence
from agentflow_core.evals.judge_contract import capture_judge_contract
from agentflow_core.evals.regression import (
    IncomparableRuns,
    ProductRunReceipt,
    product_question_references,
    product_scoring_receipt,
)
from agentflow_core.evals.run_models import EvaluationModelConfig
from agentflow_core.evals.run_records import latest_promotion_evaluation_run_id
from agentflow_core.evals.run_requests import EvaluationJudgeCreateRequest
from agentflow_core.evaluation_runs.evaluation_run_service import EvaluationRunService
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.agent_models import AgentConfig
from agentflow_core.models.evaluation_configuration import EvaluationAgentConfiguration

router = APIRouter(prefix="/agent-lab/sessions", tags=["Agent Lab evaluations"])


class SavedAgentEvaluationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    configuration_fingerprint: StrictStr = Field(pattern=r"^[a-f0-9]{64}$")
    max_cost_usd: StrictStr = Field(pattern=r"^(0|[1-9][0-9]{0,6})(\.[0-9]{1,8})?$")

    @field_validator("max_cost_usd")
    @classmethod
    def positive_cap(cls, value: str) -> str:
        return LabEvaluationRequest.positive_cap(value)


class SavedAgentEvaluationResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    agent_id: str
    configuration_fingerprint: str
    validation_run_id: str
    validation_candidate_position: int
    question_count: int
    trials_per_question: int = 1
    distinct_question_count: int
    source_passed: int
    validated_passed: int
    run_id: str | None = None
    request_id: str | None = None
    status: Literal["not_started", "queued", "running", "completed", "failed", "cancelled"]
    comparison: Literal["pending", "measured", "incomparable"]
    reason: str | None = None
    saved_agent_passed: int | None = None
    improved: int | None = None
    regressed: int | None = None
    changed_from_validation: int | None = None


async def _target(
    session_id: str, agent_id: str, user: AuthenticatedPrincipal, *, write: bool, source_change_id: str | None = None
) -> tuple[AgentConfig, str, dict[str, Any], AgentLabPromotionEvidence, ConversationData]:
    parent = await agent_lab_session_state.require_agent_lab_session(
        session_id, user.user_id, access_level="editor" if write else "viewer"
    )
    if write and source_change_id is None:
        await agent_lab_sessions.require_writable_agent_lab_session(parent)
    db = await get_database()
    agent = await AgentDefinitionStore(db).get_agent(agent_id)
    if agent is None or not agent.is_active or agent.metadata is None:
        raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, "Promoted agent not found")
    if source_change_id is not None:
        await load_configurable_agent_config(agent_id, user)
        try:
            change = await get_source_change(agent_id, source_change_id, user)
        except PermissionError as exc:
            raise ApiError(403, ErrorCode.AGENT_LAB_SOURCE_CHANGE_FORBIDDEN, str(exc)) from exc
        if change is None or change.session_id != session_id:
            raise ApiError(404, ErrorCode.AGENT_LAB_SOURCE_CHANGE_NOT_FOUND, "Applied source change not found")
        if write and change.rolled_back_at is not None:
            raise ApiError(
                409,
                ErrorCode.AGENT_LAB_SOURCE_CHANGE_ROLLED_BACK,
                "This source change was rolled back; validate the current configuration instead",
            )
        evidence = AgentLabPromotionEvidence.model_validate(change.validation)
        return agent, change.after_fingerprint, {"promotion_receipt_id": change.id}, evidence, parent
    origin = agent.metadata.get("agent_lab_origin")
    initial = agent.metadata.get("initial_configuration")
    if not isinstance(origin, dict) or origin.get("session_id") != session_id:
        raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, "Promoted agent not found")
    if not isinstance(initial, dict) or not isinstance(initial.get("fingerprint"), str):
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_INITIAL_CONFIG_UNAVAILABLE,
            "This historical copy has no retained initial configuration",
        )
    try:
        evidence = await load_promotion_evidence(session_id, origin)
    except ValueError as exc:
        raise ApiError(409, ErrorCode.AGENT_LAB_PROMOTED_CONFIG_INVALID, str(exc)) from exc
    return agent, initial["fingerprint"], origin, evidence, parent


def _result(
    agent_id: str, fingerprint: str, evidence: AgentLabPromotionEvidence, run=None
) -> SavedAgentEvaluationResult:
    before, validated = evidence.baseline.questions, evidence.validated.questions
    result = SavedAgentEvaluationResult(
        agent_id=agent_id,
        configuration_fingerprint=fingerprint,
        validation_run_id=evidence.validated.run_id,
        validation_candidate_position=evidence.validated.candidate_position,
        question_count=len(before),
        trials_per_question=evidence.trials_per_question,
        distinct_question_count=len(before) // evidence.trials_per_question,
        source_passed=sum(q.verdict == "pass" for q in before),
        validated_passed=sum(q.verdict == "pass" for q in validated),
        status="not_started" if run is None else run.status,
        comparison="pending",
    )
    if run is None:
        return result
    saved = EvaluationAgentConfiguration.model_validate(run.agent_configuration)
    if (
        saved.agent_id != agent_id
        or saved.fingerprint != fingerprint
        or saved.purpose != "comparison"
        or saved.promotion_receipt_id is None
        or saved.source_run_id != evidence.validated.run_id
        or saved.source_candidate_position != evidence.validated.candidate_position
        or saved.baseline_run_id != evidence.baseline.run_id
        or saved.promotion_session_id != evidence.session_id
    ):
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_SAVED_EVALUATION_MISMATCH,
            "This evaluation belongs to a different saved agent configuration",
        )
    result.run_id, result.request_id = run.id, saved.promotion_request_id
    if run.status in {"queued", "running"}:
        return result
    try:
        after = product_scoring_receipt(
            ProductRunReceipt.model_validate(run, from_attributes=True), candidate_position=0
        )
        if len(after.questions) != len(validated):
            raise IncomparableRuns("The saved-agent check has different questions")
        for old, new in zip(validated, after.questions, strict=True):
            if (
                (old.position, old.reference_sha256) != (new.position, new.reference_sha256)
                or old.model_id != new.model_id
                or old.reasoning != new.reasoning
                or (old.judge_model_id, old.judge_reasoning, old.judge_contract_sha256)
                != (new.judge_model_id, new.judge_reasoning, new.judge_contract_sha256)
            ):
                raise IncomparableRuns(
                    "Questions, model, reasoning or scoring contract differ from the validated selection"
                )
    except IncomparableRuns as exc:
        result.comparison, result.reason = "incomparable", str(exc)
        return result
    except ValueError:
        # A receipt validation error can quote private stored values, so its text is not shown.
        result.comparison, result.reason = "incomparable", "The saved-agent scoring evidence is incomplete or invalid"
        return result
    result.comparison = "measured"
    result.saved_agent_passed = sum(q.verdict == "pass" for q in after.questions)
    result.improved = sum(
        old.verdict == "fail" and new.verdict == "pass" for old, new in zip(before, after.questions, strict=True)
    )
    result.regressed = sum(
        old.verdict == "pass" and new.verdict == "fail" for old, new in zip(before, after.questions, strict=True)
    )
    result.changed_from_validation = sum(
        old.verdict != new.verdict for old, new in zip(validated, after.questions, strict=True)
    )
    return result


@router.get("/{session_id}/created-agents/{agent_id}/evaluation", response_model=SavedAgentEvaluationResult)
async def saved_agent_evaluation(
    session_id: str,
    agent_id: str,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
    source_change_id: Annotated[str | None, Query(min_length=1, max_length=255)] = None,
) -> SavedAgentEvaluationResult:
    _, fingerprint, origin, evidence, _ = await _target(
        session_id, agent_id, current_user, write=False, source_change_id=source_change_id
    )
    db = await get_database()
    async with db.async_session_factory() as session:
        run_id = await latest_promotion_evaluation_run_id(
            session,
            agent_id=agent_id,
            promotion_session_id=session_id,
            promotion_receipt_id=origin["promotion_receipt_id"],
        )
    run = await EvaluationRunService.get_run(run_id=run_id) if run_id is not None else None
    return _result(agent_id, fingerprint, evidence, run)


@router.post(
    "/{session_id}/created-agents/{agent_id}/evaluation", response_model=SavedAgentEvaluationResult, status_code=202
)
async def evaluate_saved_agent(
    session_id: str,
    agent_id: str,
    request: SavedAgentEvaluationRequest,
    http_request: Request,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
    current_user: Annotated[
        AuthenticatedPrincipal,
        authorize(
            AGENT_AUTHOR,
            detail="A signed-in user is required to evaluate a saved agent",
            principal=Depends(get_current_principal),
        ),
    ],
    source_change_id: Annotated[str | None, Query(min_length=1, max_length=255)] = None,
) -> SavedAgentEvaluationResult:
    principal = await get_execution_principal(http_request, current_user)
    _, fingerprint, origin, evidence, _ = await _target(
        session_id, agent_id, principal, write=True, source_change_id=source_change_id
    )
    saved = await capture_configuration(agent_id, current_user.user_id)
    if request.configuration_fingerprint != fingerprint or saved.fingerprint != fingerprint:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_SOURCE_AGENT_CHANGED,
            "The agent changed since creation; validate the changed configuration before comparing it",
        )
    current_contract = capture_judge_contract(
        instructions=evals.JUDGE_INSTRUCTIONS,
        role=evals.EVALUATION_JUDGE_ROLE,
        response_format=cast(dict[str, Any], evals.EVALUATION_JUDGE_RESPONSE_FORMAT),
    )
    if any(q.judge_contract_sha256 != current_contract.sha256 for q in evidence.validated.questions):
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_SCORING_CONTRACT_CHANGED,
            "The scoring contract changed; create a newly validated promotion before comparing it",
        )
    original = await EvaluationRunService.get_run(run_id=evidence.validated.run_id)
    if original is None:
        raise ApiError(
            409, ErrorCode.AGENT_LAB_VALIDATION_QUESTIONS_UNAVAILABLE, "The validated questions are no longer available"
        )
    try:
        reference = ProductRunReceipt.model_validate(original, from_attributes=True)
        if product_question_references(reference) != [
            (q.position, q.reference_sha256) for q in evidence.validated.questions
        ]:
            raise ValueError("The retained validation questions changed")
    except ValueError as exc:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_VALIDATION_QUESTIONS_UNAVAILABLE,
            "The retained validation questions changed or are incomplete",
        ) from exc
    selected = evidence.validated.questions[0]
    if saved.model_id != selected.model_id or saved.reasoning != selected.reasoning:
        raise ApiError(
            409,
            ErrorCode.AGENT_LAB_SAVED_MODEL_MISMATCH,
            "The persisted agent does not retain the validated model and reasoning",
        )
    judge_id, judge = await evals.evaluation_judge_config(
        EvaluationJudgeCreateRequest(model_id=selected.judge_model_id, reasoning=selected.judge_reasoning),
        principal=principal,
    )
    judge_overrides = await EvaluationRunService.get_judge_request_overrides(run_id=evidence.validated.run_id)
    await evals.require_runnable_evaluation_models(
        principal.tenant_name,
        principal=principal,
        candidate_model_ids=[selected.model_id],
        judge_model_ids=[selected.judge_model_id],
    )
    configuration = saved.model_copy(
        update={
            "purpose": "comparison",
            "baseline_run_id": evidence.baseline.run_id,
            "source_run_id": evidence.validated.run_id,
            "source_candidate_position": evidence.validated.candidate_position,
            "promotion_session_id": session_id,
            "promotion_receipt_id": origin["promotion_receipt_id"],
            "promotion_request_id": idempotency_key,
            "promotion_judge_contract_sha256": current_contract.sha256,
        }
    )
    try:
        run_id = await EvaluationRunService.create_run(
            question_set_ids=cast(list[str], original.question_set_ids),
            agent_id=agent_id,
            candidates=[EvaluationModelConfig(model_id=selected.model_id, reasoning=selected.reasoning)],
            judge_agent_id=judge_id,
            judge=EvaluationModelConfig(
                model_id=judge.model_id,
                reasoning=judge.reasoning,
                request_overrides=judge_overrides,
            ),
            execution_principal=principal,
            idempotency_key=idempotency_key,
            max_cost_usd=Decimal(request.max_cost_usd),
            snapshot_questions=[
                EvaluationQuestionInput(
                    turns=q.turns,
                    scenario_id=q.scenario_id,
                    eval_environment=q.eval_environment,
                    tool_mocks=q.tool_mocks,
                    tool_effects_mode=q.tool_effects_mode,
                )
                for q in original.questions
            ],
            agent_configuration=configuration.model_dump(mode="json"),
        )
    except ValueError as exc:
        raise ApiError(409, ErrorCode.AGENT_LAB_EVALUATION_REQUEST_INVALID, str(exc)) from exc
    run = await EvaluationRunService.get_run(run_id=run_id)
    if run is None:
        raise ApiError(
            503,
            ErrorCode.AGENT_LAB_ACCEPTED_EVALUATION_UNAVAILABLE,
            "The accepted evaluation could not be loaded; refresh to recover it",
        )
    return _result(agent_id, fingerprint, evidence, run)
