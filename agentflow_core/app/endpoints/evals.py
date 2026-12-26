"""Authenticated evaluation entry points over the existing chat path."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable, Mapping
from datetime import datetime, timezone
from decimal import Decimal
from functools import partial
import hashlib
import json
from typing import Annotated, Any, Literal, cast
from uuid import uuid4

from fastapi import APIRouter, Body, Depends, Header, Path, Query
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict
from starlette.requests import Request as StarletteRequest

from agentflow_core.agent_chat_error_classifier import classify_agent_chat_error
from agentflow_core.app import candidate_config
from agentflow_core.app.agent_chat_execution import execute_agent_chat
from agentflow_core.app.api_errors import ApiError, legacy_detail_message
from agentflow_core.app.candidate_setup import attempt_setup, require_unchanged_setup
from agentflow_core.app.conversations.conversation_trace_service import get_conversation_trace
from agentflow_core.app.endpoints.cancellation import cancel_active_runs_for_conversation
from agentflow_core.app.endpoints.chat_replay import existing_chat_response_payload
from agentflow_core.app.endpoints.detached_stream import agent_turn_http_response
from agentflow_core.app.endpoints.eval_bulk_headroom import require_bulk_action_headroom
from agentflow_core.app.endpoints.eval_question_set_listing import evaluation_page_context
from agentflow_core.app.endpoints.eval_question_set_routes import (
    _user_only,
    create_evaluation_question_set,
    router as question_sets_router,
)
from agentflow_core.app.endpoints.eval_question_sets import EvaluationQuestionSetRequest, EvaluationQuestionSetResponse
from agentflow_core.app.endpoints.eval_report_responses import (
    EvaluationRunReportResponse,
    budget_limit_response,
    evaluation_judge_response,
    evaluation_run_report_response,
)
from agentflow_core.app.endpoints.eval_request_models import (
    EvaluationBulkActionResponse,
    EvaluationMonthlyBudgetResponse,
    EvaluationRejudgeRequest,
    EvaluationRerunFailedRequest,
    EvaluationRerunRequest,
    EvaluationRunBudgetResponse,
    EvaluationRunPreflightResponse,
)
from agentflow_core.app.endpoints.eval_run_again import run_again_configurations, run_again_questions
from agentflow_core.app.endpoints.eval_run_responses import (
    EvaluationBulkActionPreflightResponse,
    EvaluationRunListResponse,
    EvaluationRunPageResponse,
    EvaluationRunResponse,
    _evaluation_run_list_item_response,
    evaluation_run_response,
)
from agentflow_core.app.endpoints.evaluation_chat_wait import await_evaluation_chat_response, evaluation_attempt_error
from agentflow_core.app.endpoints.evaluation_conversations import (
    EvaluationConversationListResponse,
    list_evaluation_conversations,
)
from agentflow_core.app.endpoints.execution_principal import get_execution_principal
from agentflow_core.app.endpoints.principal_guards import require_user_principal
from agentflow_core.app.endpoints.request_context import set_request_tool_context
from agentflow_core.app.endpoints.shared import BaseAgentRequest, get_agent_registry
from agentflow_core.app.evaluation_work import (
    EvaluationRunSetup,
    EvaluationWorkContexts,
    evaluation_work_item,
    load_evaluation_run_setup,
    read_evaluation_work_page,
)
from agentflow_core.app.middleware.auth import get_current_principal, security
from agentflow_core.app.middleware.tracing_middleware import REQUEST_RECEIVED_AT_SCOPE_KEY
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.batch.job_store import (
    PendingJobItem,
    get_status,
    mark_completed,
    mark_failed,
    mark_processing,
    run_with_processing_lease,
    save_results,
)
from agentflow_core.budget.attempt_funding import AttemptFundingEvidence
from agentflow_core.budget.funder_admission import read_admission_headroom, read_run_headroom
from agentflow_core.budget.funder_authority import AuthorityUnavailable
from agentflow_core.budget.funder_runtime import runtime_authority
from agentflow_core.budget.provider_dispatch_attempt import (
    ProviderDispatchAttempt,
    observe_provider_dispatch_attempts,
    provider_charge_outstanding,
)
from agentflow_core.catalog.evaluation_config_integrity import require_configuration_fingerprint
from agentflow_core.config.settings import (
    AGENTFLOW_EVALUATION_CHAT_TIMEOUT_SECONDS,
    EVALUATION_CANDIDATE_CONCURRENCY_LIMIT,
    EVALUATION_JUDGE_CONCURRENCY_LIMIT,
)
from agentflow_core.context.tool_context import clear_context
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.conversations.access_control_service import ConversationAccessDenied
from agentflow_core.database.base import EXPERIMENT_ORIGIN_TYPE, is_user_visible_part
from agentflow_core.database.connection import get_async_session
from agentflow_core.database.job_control.job_claim import BatchJobClaimLost, BatchJobOwnership
from agentflow_core.domain_errors import CatalogDraftError
from agentflow_core.error_codes import ErrorCode
from agentflow_core.evals.attempt import prepare_eval_attempt, verify_eval_attempt
from agentflow_core.evals.calibration import JudgeReview
from agentflow_core.evals.context import EvalChatContext
from agentflow_core.evals.datasets import QuestionTurn
from agentflow_core.evals.environments import (
    EvalEnvironmentAttemptPhase,
    EvalEnvironmentAttemptRequest,
    EvalEnvironmentError,
)
from agentflow_core.evals.fair_turns import FairTurns
from agentflow_core.evals.judge_artifacts import earlier_artifacts, save_turn_artifacts
from agentflow_core.evals.judge_contract import (
    EVALUATION_JUDGE_AGENT_NAME,
    EVALUATION_JUDGE_RESPONSE_FORMAT,
    EVALUATION_JUDGE_ROLE,
    EvaluationJudgeContract,
    InsufficientJudgeEvidence,
    capture_judge_contract,
    parse_judge_reply,
)
from agentflow_core.evals.judge_input import (
    JUDGE_INSTRUCTIONS,
    JUDGE_MAX_CHARS,
    JudgeTurn,
    build_judge_message,
    curated_judge_trace,
    ensure_judge_capacity,
    judge_context,
    tool_requirement_failures,
)
from agentflow_core.evals.judge_reviews import (
    JudgeReviewConflict,
    JudgeReviewInput,
    JudgeReviewNotFound,
    RunJudgeCalibration,
    RunJudgeReviews,
    get_run_judge_calibration,
    get_run_judge_reviews,
    record_judge_review,
    reviewed_judge_inputs,
)
from agentflow_core.evals.outcomes import EvaluationCandidateAttemptUpdate, EvaluationJudgeAttemptUpdate
from agentflow_core.evals.run_models import EvaluationBulkKind, EvaluationModelConfig
from agentflow_core.evals.run_records import EvaluationRunRecord
from agentflow_core.evals.run_requests import (
    EvaluationJudgeCreateRequest,
    EvaluationRunCreateRequest,
)
from agentflow_core.evaluation_runs.evaluation_run_service import (
    EvaluationQuestionSetNotFoundError,
    EvaluationRunService,
)
from agentflow_core.evaluation_runs.reports import failed_candidate_attempts, rejudge_candidate_attempts, run_judge
from agentflow_core.evaluation_runs.skill_draft_preview_service import publish_preview, require_private_preview_access
from agentflow_core.evaluation_runs.skill_preview_acceptance import preview_plan
from agentflow_core.execution.model_policy_snapshot import (
    require_runtime_model_policy_overlay,
    runtime_model_policy_overlay_scope,
)
from agentflow_core.execution.request_lock import RequestLockUnavailable
from agentflow_core.execution.runtime_scope_snapshot import RuntimeScopeSnapshot
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.listing_cursor import decode_timestamptz_cursor, encode_timestamp_cursor
from agentflow_core.llm.model_registry import (
    is_supported_model,
)
from agentflow_core.llm.reasoning import (
    ReasoningConfig,
    agent_turn_reasoning,
    reasoning_config_label,
)
from agentflow_core.llm.tenant_model_policy import TenantModelPolicyError
from agentflow_core.models.candidate_config_overrides import request_settings
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.plugins.budget_context import BudgetContext, RunBudget
from agentflow_core.security.redaction import redact_text, redact_value
from agentflow_core.tenant_models.model_settings import resolve_model_access_availability
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service
from agentflow_core.utils.async_tasks import bounded_gather, queue_items
from agentflow_core.utils.loop_local import LoopKeyed
from agentflow_core.utils.validation import is_unpadded_str

router = APIRouter(prefix="/evals", tags=["Evaluations"])
_REQUEST_RECOVERY_USER = _user_only(detail="Evaluation request recovery requires a user principal.")
_JUDGE_REVIEW_USER = _user_only(detail="Judge reviews require a user principal.")
_RUN_USER = _user_only(detail="Evaluation runs require a user principal.")
_CHAT_USER = _user_only(detail="Evaluation chat requires a user principal.")
logger = get_logger()

_EVALUATION_ADMISSION_MAX_ATTEMPTS = 3
_EVALUATION_ADMISSION_MAX_RETRY_DELAY_SECONDS = 5
# Per tenant: the candidate and judge executions that all of its runs in this process share.
_candidate_turns: LoopKeyed[str, FairTurns] = LoopKeyed(lambda: FairTurns(EVALUATION_CANDIDATE_CONCURRENCY_LIMIT))
_judge_turns: LoopKeyed[str, FairTurns] = LoopKeyed(lambda: FairTurns(EVALUATION_JUDGE_CONCURRENCY_LIMIT))


async def _submit_evaluation_chat(
    submit: Callable[[], Awaitable[dict[str, Any]]],
    *,
    armed: list[ProviderDispatchAttempt],
    attempt_id: str,
) -> dict[str, Any]:
    for admission in range(_EVALUATION_ADMISSION_MAX_ATTEMPTS):
        try:
            return await submit()
        except RequestLockUnavailable as exc:
            # An ambiguous lease or a possibly paid dispatch must never be replayed.
            if (
                armed
                or admission == _EVALUATION_ADMISSION_MAX_ATTEMPTS - 1
                or exc.retry_after_seconds > _EVALUATION_ADMISSION_MAX_RETRY_DELAY_SECONDS
            ):
                raise
            logger.warning(
                "Retrying evaluation request coordination",
                event="evaluation_coordination_retry",
                data={
                    "attempt_id": attempt_id,
                    "submission": admission + 1,
                    "retry_after_seconds": exc.retry_after_seconds,
                },
            )
            await asyncio.sleep(exc.retry_after_seconds)
    raise AssertionError("Evaluation admission attempts must be positive")


class _EvaluationChatFailure(RuntimeError):
    def __init__(self, message: str, error_category: str) -> None:
        super().__init__(message)
        self.error_category = error_category


class EvaluationTimeLimitExceeded(TimeoutError):
    """The harness's own per-attempt time limit expired; the chat itself reported no timeout."""


def _evaluation_error_category(exc: BaseException) -> str:
    if isinstance(exc, _EvaluationChatFailure):
        return exc.error_category
    if isinstance(exc, EvaluationTimeLimitExceeded):
        return "evaluation_timeout"
    if isinstance(exc, TimeoutError):
        return "provider_timeout"
    classification = classify_agent_chat_error(exc=exc)
    return classification["error_category"]


def _require_completed_evaluation_chat(response: dict[str, Any], *, role: str) -> None:
    run_status = response.get("run_status")
    if run_status == "completed":
        return
    if run_status not in {"failed", "cancelled"}:
        raise RuntimeError(f"Evaluation {role} chat has invalid terminal run_status {run_status!r}")

    error = response.get("error")
    safe_error = redact_value(error, max_string=500)
    error_text = (
        json.dumps(safe_error, ensure_ascii=False, sort_keys=True) if safe_error is not None else "no error detail"
    )
    error_type = error.get("error_type") if isinstance(error, dict) else None
    status_code = error.get("status_code") if isinstance(error, dict) else None
    # A stopped run persists no error of its own; its status is the evidence.
    error_category = (
        "request_cancelled"
        if run_status == "cancelled"
        else "provider_timeout"
        if error_type in {"TimeoutError", "LiteLLMTimeout"}
        else classify_agent_chat_error(
            error_type=error_type if isinstance(error_type, str) else None,
            error_message=error.get("error_message") if isinstance(error, dict) else None,
            status_code=status_code if type(status_code) is int else None,
        )["error_category"]
    )
    message = redact_text(f"Evaluation {role} chat ended with {run_status}: {error_text}", max_chars=500)
    raise _EvaluationChatFailure(message, error_category)


async def require_tenant_evaluation_run(
    run_id: str, current_user: AuthenticatedPrincipal, *, allow_skill_preview: bool = True
) -> EvaluationRunRecord:
    """Return a run the caller may read and act on: view, report, rerun or cancel.

    Evaluations are shared by tenant: any user of the tenant sees and acts on every run, whoever launched it. The
    caller's tenant database is the only place the run is looked up, so another tenant's run is not found (404).
    """
    require_user_principal(current_user, detail="Evaluation runs require a user principal.")
    private_preview = await _require_private_preview_access(run_id, current_user)
    if private_preview and not allow_skill_preview:
        raise ApiError(
            409,
            ErrorCode.EVALUATION_SKILL_PREVIEW_DRAFT_REQUIRED,
            "Start or recover skill previews from their draft Save panel",
        )
    run = await EvaluationRunService.get_run(run_id=run_id)
    if run is None:
        raise ApiError(404, ErrorCode.EVALUATION_RUN_NOT_FOUND, f"Evaluation run '{run_id}' was not found")
    return run


class EvaluationRequestLookup(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str | None
    cancel_requested: bool
    owner_user_id: str
    tenant_name: str
    authority_sha256: str


@router.get("/requests/{idempotency_key}", response_model=EvaluationRequestLookup)
async def lookup_evaluation_request(
    idempotency_key: Annotated[str, Path(min_length=1, max_length=128)],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
) -> EvaluationRequestLookup:
    return await _evaluation_request_lookup(idempotency_key, current_user)


async def _evaluation_request_lookup(
    idempotency_key: str, current_user: AuthenticatedPrincipal
) -> EvaluationRequestLookup:
    require_user_principal(current_user, detail="Evaluation request recovery requires a user principal.")
    if idempotency_key != idempotency_key.strip():
        raise ApiError(
            422,
            ErrorCode.EVALUATION_REQUEST_KEY_INVALID,
            "Use the exact evaluation request key without surrounding whitespace",
        )
    retained = await EvaluationRunService.get_request_receipt(caller=current_user, idempotency_key=idempotency_key)
    run_id = retained.run_id if retained is not None else None
    if retained is not None and run_id is None and not retained.cancel_requested:
        raise ApiError(
            409,
            ErrorCode.EVALUATION_REQUEST_KEY_RETIRED,
            "The accepted evaluation was removed; its request key cannot be reused",
        )
    if run_id is not None:
        await _require_private_preview_access(run_id, current_user)

    scope = RuntimeScopeSnapshot.capture(current_user)
    authority = EvaluationRunService._fingerprint(
        {
            "owner_user_id": current_user.user_id,
            "tenant_name": current_user.tenant_name,
            "credential_identity": current_user.credential_identity.model_dump(
                mode="json", exclude_computed_fields=True
            )
            if current_user.credential_identity is not None
            else None,
            "token_scopes": sorted(current_user.token_scopes),
            "token_use": current_user.token_use,
            "scope": scope.to_payload() if scope is not None else None,
        }
    )
    return EvaluationRequestLookup(
        run_id=run_id,
        cancel_requested=retained.cancel_requested if retained is not None else False,
        owner_user_id=current_user.user_id,
        tenant_name=current_user.tenant_name,
        authority_sha256=authority,
    )


@router.post("/requests/{idempotency_key}/cancel", response_model=EvaluationRequestLookup)
async def cancel_evaluation_request(
    idempotency_key: Annotated[str, Path(min_length=1, max_length=128)],
    current_user: Annotated[AuthenticatedPrincipal, _REQUEST_RECOVERY_USER],
) -> EvaluationRequestLookup:
    # Recheck current access before recording intent for an already accepted private run.
    await _evaluation_request_lookup(idempotency_key, current_user)
    run_id = await EvaluationRunService.cancel_request(caller=current_user, idempotency_key=idempotency_key)
    if run_id is not None:
        await _cancel_evaluation_run_for_user(run_id, current_user)
    return await _evaluation_request_lookup(idempotency_key, current_user)


async def _require_private_preview_access(run_id: str, principal: AuthenticatedPrincipal) -> bool:
    try:
        return await require_private_preview_access(run_id, principal.user_id)
    except (ConversationAccessDenied, CatalogDraftError) as exc:
        raise ApiError(404, ErrorCode.EVALUATION_RUN_NOT_FOUND, "Evaluation run was not found") from exc


async def save_review_set(
    run: EvaluationRunRecord, principal: AuthenticatedPrincipal, split: Literal["development", "holdout"]
) -> tuple[EvaluationQuestionSetResponse, list[dict[str, Any]]]:
    examples = await reviewed_judge_inputs(run.id)
    if run.status != "completed" or not examples:
        raise ApiError(
            409, ErrorCode.EVALUATION_RUN_REQUEST_INVALID, "Choose a completed run with reviewed model answers."
        )
    if split == "holdout" and any(row["used"] for row in examples):
        raise ApiError(
            409,
            ErrorCode.EVALUATION_RUN_REQUEST_INVALID,
            "These answers were already used for improvement. Choose fresh answers.",
        )
    try:
        request = EvaluationQuestionSetRequest.model_validate(
            {
                "name": f"Judge {split} · {run.name or run.id}",
                "questions": [
                    {
                        "scenario_id": row["id"],
                        "tool_effects_mode": "isolated",
                        "turns": [
                            {
                                "question": row["content"],
                                "expected_answer": row["human"],
                                "reviewed_turn_count": row["turn_count"],
                                "reviewer_type": "human",
                                "review_split": split,
                            }
                        ],
                    }
                    for row in examples
                ],
            }
        )
    except ValueError as exc:
        raise ApiError(
            409, ErrorCode.EVALUATION_RUN_REQUEST_INVALID, "A reviewed answer has incomplete evidence."
        ) from exc
    key = hashlib.sha256(request.model_dump_json().encode()).hexdigest()
    return await create_evaluation_question_set(request, principal, idempotency_key=f"reviews-{key}"), examples


@router.post("/runs/{run_id}/judge-holdout", response_model=EvaluationQuestionSetResponse)
async def save_judge_holdout(
    run_id: str, current_user: AuthenticatedPrincipal = _JUDGE_REVIEW_USER
) -> EvaluationQuestionSetResponse:
    run = await require_tenant_evaluation_run(run_id, current_user, allow_skill_preview=False)
    if run.owner_user_id != current_user.user_id:
        raise ApiError(403, ErrorCode.EVALUATION_RUN_REQUEST_INVALID, "Only the run owner can reserve its answers.")
    saved, _ = await save_review_set(run, current_user, "holdout")
    return saved


@router.get("/runs/{run_id}/judge-calibration", response_model=RunJudgeCalibration)
async def show_judge_calibration(
    run_id: str, current_user: AuthenticatedPrincipal = Depends(get_current_principal)
) -> RunJudgeCalibration:
    require_user_principal(current_user, detail="Judge calibration requires a user principal.")
    await _require_private_preview_access(run_id, current_user)
    try:
        result = await get_run_judge_calibration(run_id)
        if result.label_count:
            examples = await reviewed_judge_inputs(run_id)
            result.can_reserve = bool(examples) and not any(row["used"] for row in examples)
        return result
    except JudgeReviewNotFound as exc:
        raise ApiError(404, ErrorCode.EVALUATION_JUDGE_REVIEW_NOT_FOUND, str(exc)) from exc


@router.get("/runs/{run_id}/judge-reviews", response_model=RunJudgeReviews)
async def list_judge_reviews(
    run_id: str, current_user: AuthenticatedPrincipal = Depends(get_current_principal)
) -> RunJudgeReviews:
    require_user_principal(current_user, detail="Judge reviews require a user principal.")
    await _require_private_preview_access(run_id, current_user)
    try:
        return await get_run_judge_reviews(run_id)
    except JudgeReviewNotFound as exc:
        raise ApiError(404, ErrorCode.EVALUATION_JUDGE_REVIEW_NOT_FOUND, str(exc)) from exc


@router.put("/runs/{run_id}/judge-attempts/{attempt_id}/review", response_model=JudgeReview)
async def review_judge_attempt(
    run_id: str,
    attempt_id: str,
    body: JudgeReviewInput,
    current_user: AuthenticatedPrincipal = _JUDGE_REVIEW_USER,
) -> JudgeReview:
    await _require_private_preview_access(run_id, current_user)
    try:
        return await record_judge_review(run_id, attempt_id, current_user.user_id, body)
    except JudgeReviewNotFound as exc:
        raise ApiError(404, ErrorCode.EVALUATION_JUDGE_REVIEW_NOT_FOUND, str(exc)) from exc
    except JudgeReviewConflict as exc:
        raise ApiError(409, ErrorCode.EVALUATION_JUDGE_REVIEW_CONFLICT, str(exc)) from exc


async def validate_run_agent(agent_id: str) -> None:
    registry = get_agent_registry()
    result = await registry.get_agents_by_id([agent_id])
    if result.errors_by_id:
        raise ApiError(
            503,
            ErrorCode.AGENT_REGISTRY_UNAVAILABLE,
            "The agent catalog could not validate the requested evaluation agent.",
        )
    if result.agents_by_id.get(agent_id) is None:
        raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, f"Evaluation agent was not found: {agent_id}")


async def evaluation_judge_config(
    requested: EvaluationJudgeCreateRequest | None, *, principal: AuthenticatedPrincipal
) -> tuple[str, EvaluationModelConfig]:
    """The judge agent and the judge a run uses: the requested one, else the agent's model and reasoning.

    A judge agent without a configured model resolves one through the tenant model waterfall.
    """
    judge = await get_agent_registry().get_agent_by_name(EVALUATION_JUDGE_AGENT_NAME)
    if judge is None:
        raise ApiError(503, ErrorCode.EVALUATION_JUDGE_UNAVAILABLE, "The evaluation judge agent is not available.")
    judge_agent_id = getattr(judge, "_db_agent_id", None)
    judge_config = getattr(judge, "config", None)
    judge_llm_config = getattr(judge_config, "llm_config", None)
    judge_model_id = judge_llm_config.get("model") if isinstance(judge_llm_config, dict) else None
    if not isinstance(judge_agent_id, str) or not judge_agent_id or judge_agent_id != judge_agent_id.strip():
        raise ApiError(
            503,
            ErrorCode.EVALUATION_JUDGE_IDENTITY_INVALID,
            "The evaluation judge agent has invalid persisted identity.",
        )
    if requested is not None:
        return judge_agent_id, EvaluationModelConfig(model_id=requested.model_id, reasoning=requested.reasoning)
    if judge_model_id is None:
        try:
            judge_model_id = (
                await get_tenant_llm_service().resolve_model(
                    principal.tenant_name,
                    None,
                    task="the evaluation judge",
                    principal=principal,
                    require_json_schema=True,
                )
            ).model
        except TenantModelPolicyError as exc:
            raise ApiError(422, ErrorCode.TENANT_MODEL_POLICY_VIOLATION, str(exc)) from exc
    if not isinstance(judge_model_id, str) or not judge_model_id or judge_model_id != judge_model_id.strip():
        raise ApiError(
            503, ErrorCode.EVALUATION_JUDGE_MODEL_INVALID, "The evaluation judge agent has an invalid configured model."
        )
    configured_reasoning = agent_turn_reasoning(
        judge_llm_config if isinstance(judge_llm_config, dict) else {}, judge_model_id
    )
    return judge_agent_id, EvaluationModelConfig(model_id=judge_model_id, reasoning=configured_reasoning)


async def require_runnable_evaluation_models(
    tenant_id: str,
    *,
    principal: AuthenticatedPrincipal,
    candidate_model_ids: Iterable[str],
    judge_model_ids: Iterable[str],
) -> None:
    """Refuse to plan attempts that dispatch would refuse before sending them.

    Applies the chat path's own checks: the tenant policy resolution an explicit
    model override gets (no fallback), and the model access rule shared by the
    model picker and model enablement.
    """
    service = get_tenant_llm_service()
    policy = await service.get_model_policy(tenant_id)

    async def unavailable_reason(model_id: str, *, judge: bool) -> str | None:
        try:
            await service.resolve_model(
                tenant_id,
                model_id,
                allow_fallback=False,
                require_json_schema=judge,
                effective_policy=policy,
                principal=principal,
            )
        except TenantModelPolicyError as exc:
            return str(exc)
        availability = resolve_model_access_availability(model_id)
        return None if availability.available else availability.reason

    unavailable_candidates = [
        {"model_id": model_id, "reason": reason}
        for model_id in dict.fromkeys(candidate_model_ids)
        if (reason := await unavailable_reason(model_id, judge=False)) is not None
    ]
    if unavailable_candidates:
        error_detail = {
            "message": "Evaluation models cannot run for this tenant: "
            + "; ".join(f"{item['model_id']}: {item['reason']}" for item in unavailable_candidates),
            "models": unavailable_candidates,
        }
        raise ApiError(
            422,
            ErrorCode.EVALUATION_MODELS_UNAVAILABLE,
            legacy_detail_message(error_detail),
            error_detail,
            legacy_detail=error_detail,
        )
    for model_id in dict.fromkeys(judge_model_ids):
        if (reason := await unavailable_reason(model_id, judge=True)) is not None:
            raise ApiError(
                422,
                ErrorCode.EVALUATION_JUDGE_MODEL_UNAVAILABLE,
                f"The evaluation judge model '{model_id}' cannot run for this tenant: {reason}",
            )


def require_recorded_model_in_catalog(model_id: str) -> None:
    """Reject reusing a recorded evaluation model that the current catalog no longer carries."""
    if is_supported_model(model_id):
        return
    reason = f"Model '{model_id}' is no longer in the model catalog."
    error_detail = {
        "message": f"Evaluation models cannot run for this tenant: {model_id}: {reason}",
        "models": [{"model_id": model_id, "reason": reason}],
    }
    raise ApiError(
        422,
        ErrorCode.EVALUATION_MODELS_UNAVAILABLE,
        legacy_detail_message(error_detail),
        error_detail,
        legacy_detail=error_detail,
    )


def _rejudge_config(run: Any, request: EvaluationRejudgeRequest) -> EvaluationModelConfig:
    """The judge a re-judge dispatches with: the request's override, else the run's judge."""
    if request.judge is None:
        return run_judge(run)
    return EvaluationModelConfig(model_id=request.judge.model_id, reasoning=request.judge.reasoning)


def _require_unpadded_key(idempotency_key: str) -> None:
    if not is_unpadded_str(idempotency_key):
        raise ApiError(
            400, ErrorCode.EVALUATION_REQUEST_KEY_INVALID, "Idempotency-Key must not include surrounding whitespace"
        )


async def _require_runnable_candidate_reruns(
    run: Any, sources: list[Any], principal: AuthenticatedPrincipal, request: EvaluationRerunRequest
) -> None:
    """Check what a rerun runs: each source candidate's setup and model, and the run's judge."""
    await candidate_config.require_rerunnable_setups(sources, run.questions, principal, request)
    await require_runnable_evaluation_models(
        principal.tenant_name,
        principal=principal,
        # Legacy agent-based attempts carry no model override to check.
        candidate_model_ids=[source.model_id for source in sources if source.model_id is not None],
        judge_model_ids=[run.judge_model_id],
    )


async def _run_budget_response(run: Any, tenant_id: str) -> EvaluationRunBudgetResponse | None:
    """The run cap's live counter, or ``None`` when the run has no cap."""
    if run.max_cost_usd is None:
        return None
    try:
        limit = await read_run_headroom(
            runtime_authority(), tenant_id=tenant_id, budget=RunBudget(run_id=run.id, cap_usd=run.max_cost_usd)
        )
    except AuthorityUnavailable as exc:
        return EvaluationRunBudgetResponse(status="unavailable", unavailable_reason=str(exc), limit=None)
    return EvaluationRunBudgetResponse(status="available", unavailable_reason=None, limit=budget_limit_response(limit))


async def _monthly_budget_fields(current_user: AuthenticatedPrincipal) -> dict[str, Any]:
    """The shared and user monthly limits the caller's provider calls are admitted against, as preflight fields."""
    try:
        headroom = await read_admission_headroom(
            get_async_session,
            runtime_authority(),
            funding=AttemptFundingEvidence(
                tenant_id=current_user.tenant_name,
                captured_at=datetime.now(timezone.utc),
                context=current_user.runtime_budget_context,
                user_id=current_user.user_id,
                principal_type=current_user.principal_kind,
            ),
        )
    except AuthorityUnavailable as exc:
        return {
            "budget_status": "unavailable",
            "budget_unavailable_reason": str(exc),
            "shared_budget": None,
            "user_budget": None,
        }
    return {
        "budget_status": "available",
        "budget_unavailable_reason": None,
        "shared_budget": budget_limit_response(headroom.funder),
        "user_budget": budget_limit_response(headroom.user) if headroom.user is not None else None,
    }


@router.get("/monthly-budget")
async def evaluation_monthly_budget(
    http_request: StarletteRequest,
    current_user: AuthenticatedPrincipal = _RUN_USER,
) -> EvaluationMonthlyBudgetResponse:
    principal = await get_execution_principal(http_request, current_user)
    return EvaluationMonthlyBudgetResponse(**await _monthly_budget_fields(principal))


async def _bulk_action_preflight(
    run: Any,
    current_user: AuthenticatedPrincipal,
    *,
    kind: EvaluationBulkKind,
    count: int,
    judge: EvaluationModelConfig,
) -> EvaluationBulkActionPreflightResponse:
    """Read the run cap and the monthly limits a bulk request's provider calls are admitted against."""
    return EvaluationBulkActionPreflightResponse(
        kind=kind,
        count=count,
        judge=evaluation_judge_response(judge),
        projected_cost_usd=await EvaluationRunService.projected_bulk_cost(run, kind=kind, count=count),
        max_cost_usd=run.max_cost_usd,
        run_budget=await _run_budget_response(run, current_user.tenant_name),
        **await _monthly_budget_fields(current_user),
    )


def _turn_message_id(attempt_id: str, turn: int) -> str:
    """The user message id of one turn of a candidate attempt's conversation."""
    return f"message_{attempt_id}_turn_{turn}"


async def _candidate_turn_answers(attempt: Any, *, turn_count: int) -> list[str]:
    """The completed candidate's final answer to every turn of its conversation, in turn order.

    The k-th user message the evaluation sent opened turn k, whatever id it was sent under. The conversation's other
    user-role parts are the run's own: a parent agent's message inside a sub-agent scope, or a hidden follow-up seed.
    They are not turns, by the same visibility rule the timeline applies.
    """
    user_messages = [
        part
        for part in await ConversationService.get_conversation_parts(attempt.conversation_id, part_type="user")
        if is_user_visible_part(part.part_type, parent_call_id=part.parent_call_id, extra_metadata=part.extra_metadata)
    ]
    if len(user_messages) != turn_count:
        raise RuntimeError(
            f"Evaluation candidate conversation has {len(user_messages)} user messages for a {turn_count}-turn "
            "question, so its answers cannot be judged."
        )
    answers: list[str] = []
    for turn, user_message in enumerate(user_messages, start=1):
        response = await existing_chat_response_payload(attempt.conversation_id, user_message.id)
        if not isinstance(response, dict):
            raise RuntimeError(f"Evaluation candidate response to turn {turn} was unavailable for judging.")
        _require_completed_evaluation_chat(response, role="candidate")
        answer = response.get("assistant_message")
        if not isinstance(answer, str) or not answer:
            raise RuntimeError(f"Evaluation candidate response to turn {turn} is unavailable for judging.")
        answers.append(answer)
    return answers


async def cancel_evaluation_chat(conversation_id: str, *, tenant: str) -> bool:
    """Stop an evaluation chat's provider calls through the ordinary conversation cancellation path.

    Access to the run authorized this. The chat's registered actor is the run's launcher, or the eval-environment
    persona for environment questions, so the cancellation is scoped to the tenant, not matched to one user.
    Returns whether the cancellation request succeeded.
    """
    try:
        await cancel_active_runs_for_conversation(conversation_id, tenant=tenant, origin_type=EXPERIMENT_ORIGIN_TYPE)
        return True
    except Exception as exc:  # noqa: BLE001 - a failed stop must not suppress the attempt's accounting
        logger.error(
            "Evaluation conversation cancellation failed",
            event="evaluation.chat_cancellation_failed",
            data={
                "conversation_id": conversation_id,
                "error_type": type(exc).__name__,
                "error": redact_text(str(exc), max_chars=500),
            },
            exc_info=True,
        )
        return False


async def _expired_evaluation_chat(
    role: str, conversation_id: str | None, *, tenant: str
) -> EvaluationTimeLimitExceeded:
    """Cancel a chat that outlived the evaluation time limit and describe the expiry.

    The chat may have spent before it was stopped, so the attempt stays ``unknown`` and keeps its budget hold.
    """
    limit = f"the {AGENTFLOW_EVALUATION_CHAT_TIMEOUT_SECONDS}-second evaluation time limit"
    if conversation_id is None:
        outcome = "before its conversation was recorded, so no chat could be cancelled"
    elif await cancel_evaluation_chat(conversation_id, tenant=tenant):
        outcome = "and the chat was cancelled"
    else:
        outcome = "and cancelling the chat failed"
    return EvaluationTimeLimitExceeded(f"Evaluation {role} chat exceeded {limit} {outcome}.")


async def execute_evaluation_run(
    *,
    run_id: str,
    current_user: AuthenticatedPrincipal,
    pending_items: list[PendingJobItem],
    ownership: BatchJobOwnership,
    setup: EvaluationRunSetup | None = None,
    work_contexts: EvaluationWorkContexts | None = None,
    judge_queue: asyncio.Queue[Callable[[], Awaitable[None]]] | None = None,
) -> None:
    parsed_items, candidate_contexts, judge_contexts = await _evaluation_work_items(
        pending_items, run_id, work_contexts
    )

    if setup is None:
        setup = await load_evaluation_run_setup(run_id)
    judge_request_overrides = setup.judge_request_overrides
    lab_dispatch, saved_configuration = setup.lab_dispatch, setup.saved_configuration

    skill_preview = preview_plan(saved_configuration)

    if saved_configuration is not None and saved_configuration.get("promotion_receipt_id") is not None:
        contract = capture_judge_contract(
            instructions=JUDGE_INSTRUCTIONS,
            role=EVALUATION_JUDGE_ROLE,
            response_format=cast(dict[str, Any], EVALUATION_JUDGE_RESPONSE_FORMAT),
        )
        if saved_configuration.get("promotion_judge_contract_sha256") != contract.sha256:
            raise ValueError("The scoring contract changed after the saved-agent check was accepted")

    async def failure_status(
        exc: Exception,
        armed: list[ProviderDispatchAttempt],
        *,
        chat_running: bool,
    ) -> Literal["failed", "unknown"]:
        # Failed means no provider charge is outstanding: nothing was armed for
        # dispatch, or every armed call settled or was rejected. A chat that is
        # still running can arm another call, so its outcome stays unknown.
        if isinstance(exc, TimeoutError) or chat_running or await provider_charge_outstanding(armed):
            return "unknown"
        return "failed"

    async def record_judge_failure(judge: Any, exc: Exception) -> None:
        contract = _dispatch_contract()
        if not await EvaluationRunService.start_judge_attempt(
            run_id=run_id, ownership=ownership, judge_attempt_id=judge.id, judge_contract=contract
        ):
            return
        await EvaluationRunService.record_judge_attempt(
            run_id=run_id,
            ownership=ownership,
            outcome=EvaluationJudgeAttemptUpdate(
                judge_attempt_id=judge.id,
                status="failed",
                error=redact_text(f"{type(exc).__name__}: {exc}", max_chars=500),
                error_category=_evaluation_error_category(exc),
            ),
        )

    execute_judge = _build_judge_executor(
        run_id=run_id,
        ownership=ownership,
        current_user=current_user,
        skill_preview=skill_preview,
        judge_request_overrides=judge_request_overrides,
        failure_status=failure_status,
    )

    execute_candidate = _build_candidate_executor(
        run_id=run_id,
        ownership=ownership,
        current_user=current_user,
        skill_preview=skill_preview,
        saved_configuration=saved_configuration,
        lab_dispatch=lab_dispatch,
        setup=setup,
        failure_status=failure_status,
        record_judge_failure=record_judge_failure,
        execute_judge=execute_judge,
    )

    async def execute_work_item(item: PendingJobItem, item_type: str, attempt_id: str) -> None:
        if item_type == "candidate_attempt_id":
            question, attempt, judges = candidate_contexts[attempt_id]
            async with _candidate_turns.get(current_user.tenant_name).turn(run_id):
                score = await execute_candidate(question, attempt, judges)
        else:
            question, attempt, judge = judge_contexts[attempt_id]
            if attempt.status != "completed" or not attempt.conversation_id:
                raise ValueError("Evaluation judge rerun requires its completed candidate attempt")
            try:
                turn_answers = await _candidate_turn_answers(attempt, turn_count=len(question.turns))
            except BatchJobClaimLost:
                raise
            except Exception as exc:  # noqa: BLE001 - keep candidate complete when judge input lookup fails
                logger.warning(
                    f"Judge input lookup failed for {attempt.id}", event="evals.judge_input_failed", exc_info=True
                )
                await record_judge_failure(judge, exc)
                score = None
            else:
                score = partial(execute_judge, question, attempt, judge, turn_answers)

        async def finish() -> None:
            if score is not None:
                async with _judge_turns.get(current_user.tenant_name).turn(run_id):
                    await score()
            await save_results(ownership, [{"index": item.index, "success": True, "result": None, "error": None}])

        if score is not None and judge_queue is not None:
            await judge_queue.put(finish)
        else:
            await finish()

    workers = [asyncio.create_task(execute_work_item(*item)) for item in parsed_items]
    try:
        await asyncio.gather(*workers)
    except BaseException:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise


class _JudgeRequest(BaseAgentRequest):
    """Internal worker input only. Public chat and question limits stay unchanged."""

    message: str


async def _judge_evidence(
    attempt: Any, question: Any, turn_answers: list[str], model: str, instructions: str = JUDGE_INSTRUCTIONS
):
    judge_message = None
    raw_trace = await get_conversation_trace(attempt.conversation_id)
    artifacts = await ArtifactService.get_artifacts_by_conversation(attempt.conversation_id)
    try:
        judge_trace = curated_judge_trace(
            raw_trace, artifacts, [question_turn["question"] for question_turn in question.turns]
        )
        prior_ids = [_turn_message_id(attempt.id, i) for i in range(1, len(question.turns))]
        if prior_ids:
            judge_trace["events"].extend(await earlier_artifacts(attempt.conversation_id, prior_ids))
        tool_failures = tool_requirement_failures(
            [QuestionTurn.model_validate(turn) for turn in question.turns], judge_trace
        )
        if not tool_failures:
            judge_message = build_judge_message(
                context=judge_context(
                    eval_environment=question.eval_environment,
                ),
                turns=[
                    JudgeTurn(
                        turn=turn,
                        question=question_turn["question"],
                        expected_answer=question_turn["expected_answer"],
                        candidate_answer=answer,
                    )
                    for turn, (question_turn, answer) in enumerate(
                        zip(question.turns, turn_answers, strict=True), start=1
                    )
                ],
                trace=judge_trace,
                max_chars=JUDGE_MAX_CHARS,
                instructions=instructions,
            )
            await ensure_judge_capacity(judge_message, model)
    except InsufficientJudgeEvidence as exc:
        raise _EvaluationChatFailure(str(exc), "insufficient_judge_evidence") from exc
    except ValueError as exc:
        raise _EvaluationChatFailure(str(exc), "invalid_evaluation_input") from exc
    return tool_failures, judge_message


def _judge_verdict(
    *, judge_response, question: Any, judge: Any, judge_conversation_id: str | None
) -> EvaluationJudgeAttemptUpdate:
    try:
        reply = parse_judge_reply(judge_response, turn_count=len(question.turns))
    except InsufficientJudgeEvidence as exc:
        raise _EvaluationChatFailure(str(exc), "insufficient_judge_evidence") from exc
    except ValueError as exc:
        raise _EvaluationChatFailure(str(exc), "invalid_judge_verdict") from exc
    turn_verdicts = [turn.model_dump() for turn in reply.turns]
    outcome = EvaluationJudgeAttemptUpdate(
        judge_attempt_id=judge.id,
        status="completed",
        conversation_id=judge_conversation_id,
        verdict={**reply.model_dump(include={"verdict", "reason"}), "method": "model"},
        turn_verdicts=turn_verdicts,
    )
    return outcome


def score_reviewed_verdict(judge_id: str, answer: str, expected: str, turn_count: int) -> EvaluationJudgeAttemptUpdate:
    try:
        reply = parse_judge_reply({"assistant_message": answer}, turn_count=turn_count)
    except ValueError as exc:
        category = (
            "insufficient_judge_evidence" if isinstance(exc, InsufficientJudgeEvidence) else "invalid_judge_verdict"
        )
        return EvaluationJudgeAttemptUpdate(
            judge_attempt_id=judge_id,
            status="failed",
            error=redact_text(str(exc), max_chars=500),
            error_category=category,
        )
    verdict = "pass" if reply.verdict == expected else "fail"
    reason = f"Judge returned {reply.verdict}. Review was {expected}."
    return EvaluationJudgeAttemptUpdate(
        judge_attempt_id=judge_id,
        status="completed",
        verdict={"verdict": verdict, "reason": reason, "method": "verdict_match"},
        turn_verdicts=[{"turn": 1, "verdict": verdict, "reason": reason}],
    )


def _dispatch_contract() -> EvaluationJudgeContract:
    return capture_judge_contract(
        instructions=JUDGE_INSTRUCTIONS,
        role=EVALUATION_JUDGE_ROLE,
        response_format=cast(dict[str, Any], EVALUATION_JUDGE_RESPONSE_FORMAT),
    )


def _build_judge_executor(
    *,
    run_id: str,
    ownership: BatchJobOwnership,
    current_user: AuthenticatedPrincipal,
    skill_preview,
    judge_request_overrides,
    failure_status,
):
    async def execute_judge(question: Any, attempt: Any, judge: Any, turn_answers: list[str]) -> None:
        reviewed_count = question.turns[0].get("reviewed_turn_count")
        contract = (
            capture_judge_contract(
                instructions="Compare the structured verdict to the saved review by exact equality.",
                role="Deterministic verdict match v1",
                response_format=cast(dict[str, Any], EVALUATION_JUDGE_RESPONSE_FORMAT),
            )
            if reviewed_count is not None
            else _dispatch_contract()
        )
        if not await EvaluationRunService.start_judge_attempt(
            run_id=run_id, ownership=ownership, judge_attempt_id=judge.id, judge_contract=contract
        ):
            return
        judge_conversation_id: str | None = None
        chat_running = False
        armed: list[ProviderDispatchAttempt] = []
        deadline = asyncio.timeout(AGENTFLOW_EVALUATION_CHAT_TIMEOUT_SECONDS)
        scoring_request = (
            EvalEnvironmentAttemptRequest(
                eval_environment=question.eval_environment,
                tenant_name=current_user.tenant_name,
                owner_user_id=current_user.user_id,
                agent_id=judge.judge_agent_id,
                run_id=run_id,
                attempt_id=judge.id,
            )
            if question.eval_environment is not None
            else None
        )
        try:
            if reviewed_count is not None:
                outcome = score_reviewed_verdict(
                    judge.id, turn_answers[0], question.turns[0]["expected_answer"], reviewed_count
                )
                await EvaluationRunService.record_judge_attempt(run_id=run_id, ownership=ownership, outcome=outcome)
                return
            async with (
                deadline,
                prepare_eval_attempt(scoring_request, judge_candidate_attempt_id=attempt.id) as scoring_resources,
            ):
                try:
                    if skill_preview is not None:
                        await require_private_preview_access(run_id, current_user.user_id)
                    tool_failures, judge_message = await _judge_evidence(
                        attempt, question, turn_answers, judge.model_id, contract.instructions
                    )
                    if judge_message is not None:
                        judge_reasoning = ReasoningConfig.model_validate(judge.reasoning)
                        judge_request = _JudgeRequest(
                            **(judge_request_overrides if judge_request_overrides is not None else {}),
                            message=judge_message,
                            message_id=f"message_{judge.id}",
                            stream=False,
                            automated=True,
                            model=judge.model_id,
                            reasoning=judge_reasoning,
                            title=f"Judge · {judge.model_id} · {reasoning_config_label(judge_reasoning)}",
                            response_format=EVALUATION_JUDGE_RESPONSE_FORMAT,
                        )
                        with observe_provider_dispatch_attempts() as armed:
                            submitted = await _submit_evaluation_chat(
                                partial(
                                    execute_agent_chat,
                                    request=judge_request,
                                    id=judge.judge_agent_id,
                                    current_user=current_user,
                                    credentials=None,
                                    evaluation=EvalChatContext(
                                        experiment_id=judge.id,
                                        private_draft_id=skill_preview.source.draft_id
                                        if skill_preview is not None
                                        else None,
                                        private_draft_conversation_id=(
                                            skill_preview.draft_conversation_id if skill_preview is not None else None
                                        ),
                                    ),
                                ),
                                armed=armed,
                                attempt_id=judge.id,
                            )
                        chat_running = True
                        submitted_conversation_id = (
                            submitted.get("conversation_id") if isinstance(submitted, dict) else None
                        )
                        if isinstance(submitted_conversation_id, str):
                            judge_conversation_id = submitted_conversation_id
                            if not await EvaluationRunService.record_attempt_conversation_id(
                                run_id=run_id,
                                ownership=ownership,
                                attempt_id=judge.id,
                                attempt_type="judge",
                                conversation_id=judge_conversation_id,
                            ):
                                await cancel_evaluation_chat(judge_conversation_id, tenant=current_user.tenant_name)
                        judge_response = await await_evaluation_chat_response(submitted)
                        chat_running = False
                        _require_completed_evaluation_chat(judge_response, role="judge")
                finally:
                    if scoring_resources is not None and chat_running and judge_conversation_id is not None:
                        await cancel_evaluation_chat(judge_conversation_id, tenant=current_user.tenant_name)
                        async with asyncio.timeout(30):
                            await await_evaluation_chat_response(submitted)
            if tool_failures:
                outcome = EvaluationJudgeAttemptUpdate(
                    judge_attempt_id=judge.id,
                    status="completed",
                    verdict={
                        "verdict": "fail",
                        "method": "tool_requirements",
                        "reason": " ".join(tool_failures.values()),
                    },
                    turn_verdicts=[
                        {"turn": number, "verdict": "fail", "reason": reason}
                        for number, reason in sorted(tool_failures.items())
                    ],
                )
            else:
                response_conversation_id = judge_response.get("conversation_id")
                if not isinstance(response_conversation_id, str) or not response_conversation_id:
                    raise RuntimeError("Evaluation judge response is missing conversation_id")
                judge_conversation_id = response_conversation_id
                outcome = _judge_verdict(
                    judge_response=judge_response,
                    question=question,
                    judge=judge,
                    judge_conversation_id=judge_conversation_id,
                )
        except BatchJobClaimLost:
            raise
        except Exception as exc:  # noqa: BLE001 - keep judge failures separate from candidate outcomes
            logger.warning(f"Evaluation judge {judge.id} failed", event="evals.judge_failed", exc_info=True)
            if isinstance(exc, TimeoutError) and deadline.expired():
                exc = await _expired_evaluation_chat("judge", judge_conversation_id, tenant=current_user.tenant_name)
            elif isinstance(exc, TimeoutError) and judge_conversation_id is not None:
                await cancel_evaluation_chat(judge_conversation_id, tenant=current_user.tenant_name)
            outcome = EvaluationJudgeAttemptUpdate(
                judge_attempt_id=judge.id,
                status=await failure_status(exc, armed, chat_running=chat_running),
                conversation_id=judge_conversation_id,
                error=redact_text(f"{type(exc).__name__}: {exc}", max_chars=500),
                error_category=_evaluation_error_category(exc),
            )
        await EvaluationRunService.record_judge_attempt(
            run_id=run_id,
            ownership=ownership,
            outcome=outcome,
        )

    return execute_judge


async def _verify_candidate_turn(
    *,
    skill_preview,
    run_id: str,
    current_user: AuthenticatedPrincipal,
    saved_configuration,
    lab_dispatch,
    attempt: Any,
    setup: EvaluationRunSetup,
    turn,
) -> None:
    if skill_preview is not None:
        await require_private_preview_access(run_id, current_user.user_id)
    try:
        if saved_configuration is not None or lab_dispatch is not None:
            await require_configuration_fingerprint(
                attempt.agent_id,
                setup.owner_user_id,
                saved_configuration["fingerprint"]
                if saved_configuration is not None
                else cast(dict, lab_dispatch).get("source_config_fingerprint"),
                snapshot=saved_configuration is not None,
            )
        await require_unchanged_setup(attempt.request_overrides, setup.owner_user_id)
    except ValueError as exc:
        raise _EvaluationChatFailure(str(exc), "validation_error") from exc
    if turn > 1:
        await verify_eval_attempt(EvalEnvironmentAttemptPhase.RESUME)
    if turn > 1 and await EvaluationRunService.run_cancelled(run_id=run_id):
        raise _EvaluationChatFailure(f"Run cancelled before turn {turn} was sent.", "request_cancelled")


def _candidate_request(*, attempt: Any, question_turn, turn, resources) -> BaseAgentRequest:
    # Every turn resolves the same conversation by its experiment origin.
    settings = request_settings(attempt.request_overrides)
    if question_turn.get("reviewed_turn_count") is not None:
        settings["response_format"] = EVALUATION_JUDGE_RESPONSE_FORMAT
    candidate_request = BaseAgentRequest(
        **settings,
        message=question_turn["question"],
        message_id=_turn_message_id(attempt.id, turn),
        stream=False,
        automated=True,
        knowledge_bases=(
            list(resources.knowledge_base_ids)
            if resources is not None and resources.knowledge_base_ids is not None
            else None
        ),
        model=attempt.model_id,
        reasoning=ReasoningConfig.model_validate(attempt.reasoning),
        # Conversation search returns this title to the candidate and the blinded judge.
        title="Evaluation candidate",
    )
    return candidate_request


async def _submit_candidate_turn(
    *,
    armed_turns: list[list[ProviderDispatchAttempt]],
    candidate_request,
    attempt: Any,
    current_user: AuthenticatedPrincipal,
    question: Any,
    skill_preview,
):
    with observe_provider_dispatch_attempts() as armed:
        armed_turns.append(armed)
        submitted = await _submit_evaluation_chat(
            partial(
                execute_agent_chat,
                request=candidate_request,
                id=attempt.agent_id,
                current_user=current_user,
                credentials=None,
                evaluation=EvalChatContext(
                    environment=question.eval_environment,
                    experiment_id=attempt.id,
                    tool_mocks=question.tool_mocks,
                    tool_effects_mode=question.tool_effects_mode,
                    proposed_setup=attempt_setup(attempt, skill_preview),
                    private_draft_id=(skill_preview.source.draft_id if skill_preview is not None else None),
                    private_draft_conversation_id=(
                        skill_preview.draft_conversation_id if skill_preview is not None else None
                    ),
                ),
            ),
            armed=armed,
            attempt_id=attempt.id,
        )
    return submitted


def _build_candidate_executor(
    *,
    run_id: str,
    ownership: BatchJobOwnership,
    current_user: AuthenticatedPrincipal,
    skill_preview,
    saved_configuration,
    lab_dispatch,
    setup: EvaluationRunSetup,
    failure_status,
    record_judge_failure,
    execute_judge,
):
    async def execute_candidate(
        question: Any,
        attempt: Any,
        judge_attempts: list[Any],
    ) -> Callable[[], Awaitable[None]] | None:
        if await EvaluationRunService.start_candidate_attempt(
            run_id=run_id,
            ownership=ownership,
            attempt_id=attempt.id,
        ):
            conversation_id: str | None = None
            chat_running = False
            armed_turns: list[list[ProviderDispatchAttempt]] = []
            turn_answers: list[str] = []
            turn = 1
            deadline: asyncio.Timeout | None = None
            try:
                preparation = (
                    EvalEnvironmentAttemptRequest(
                        eval_environment=question.eval_environment,
                        tenant_name=current_user.tenant_name,
                        owner_user_id=current_user.user_id,
                        agent_id=attempt.agent_id,
                        run_id=run_id,
                        attempt_id=attempt.id,
                    )
                    if question.eval_environment is not None
                    else None
                )
                async with prepare_eval_attempt(preparation) as resources:
                    try:
                        for turn, question_turn in enumerate(question.turns, start=1):
                            await _verify_candidate_turn(
                                skill_preview=skill_preview,
                                run_id=run_id,
                                current_user=current_user,
                                saved_configuration=saved_configuration,
                                lab_dispatch=lab_dispatch,
                                attempt=attempt,
                                setup=setup,
                                turn=turn,
                            )
                            deadline = asyncio.timeout(AGENTFLOW_EVALUATION_CHAT_TIMEOUT_SECONDS)
                            async with deadline:
                                candidate_request = _candidate_request(
                                    attempt=attempt, question_turn=question_turn, turn=turn, resources=resources
                                )
                                submitted = await _submit_candidate_turn(
                                    armed_turns=armed_turns,
                                    candidate_request=candidate_request,
                                    attempt=attempt,
                                    current_user=current_user,
                                    question=question,
                                    skill_preview=skill_preview,
                                )
                                chat_running = True
                                submitted_conversation_id = (
                                    submitted.get("conversation_id") if isinstance(submitted, dict) else None
                                )
                                if conversation_id is None and isinstance(submitted_conversation_id, str):
                                    conversation_id = submitted_conversation_id
                                    if not await EvaluationRunService.record_attempt_conversation_id(
                                        run_id=run_id,
                                        ownership=ownership,
                                        attempt_id=attempt.id,
                                        attempt_type="candidate",
                                        conversation_id=conversation_id,
                                    ):
                                        await cancel_evaluation_chat(conversation_id, tenant=current_user.tenant_name)
                                response = await await_evaluation_chat_response(submitted)
                                chat_running = False
                            response_conversation_id = response.get("conversation_id")
                            _require_completed_evaluation_chat(response, role="candidate")
                            if not isinstance(response_conversation_id, str) or not response_conversation_id:
                                raise RuntimeError("Evaluation attempt response is missing conversation_id")
                            if conversation_id is not None and response_conversation_id != conversation_id:
                                raise RuntimeError(f"Evaluation attempt answered turn {turn} outside its conversation")
                            conversation_id = response_conversation_id
                            answer = response.get("assistant_message")
                            if not isinstance(answer, str) or not answer:
                                raise RuntimeError("Evaluation attempt response is missing assistant_message")
                            if turn < len(question.turns):
                                await save_turn_artifacts(conversation_id, _turn_message_id(attempt.id, turn), turn)
                            turn_answers.append(answer)
                    finally:
                        if resources is not None and chat_running and conversation_id is not None:
                            await cancel_evaluation_chat(conversation_id, tenant=current_user.tenant_name)
                            # Cancellation requests are best effort. Keep the staging lease until terminal readback.
                            async with asyncio.timeout(30):
                                await await_evaluation_chat_response(submitted)
            except Exception as exc:  # noqa: BLE001 - isolate provider failures to this attempt
                if isinstance(exc, BatchJobClaimLost):
                    raise
                if isinstance(exc, TimeoutError) and deadline is not None and deadline.expired():
                    exc = await _expired_evaluation_chat("candidate", conversation_id, tenant=current_user.tenant_name)
                elif isinstance(exc, TimeoutError) and conversation_id is not None:
                    await cancel_evaluation_chat(conversation_id, tenant=current_user.tenant_name)
                armed = [dispatch for turn_armed in armed_turns for dispatch in turn_armed]
                await EvaluationRunService.record_candidate_attempt(
                    run_id=run_id,
                    ownership=ownership,
                    outcome=EvaluationCandidateAttemptUpdate(
                        attempt_id=attempt.id,
                        status=await failure_status(exc, armed, chat_running=chat_running),
                        conversation_id=conversation_id,
                        error=evaluation_attempt_error(exc, attempt.id),
                        error_category=_evaluation_error_category(exc),
                        failed_turn=turn,
                    ),
                )
                return
            attempt.conversation_id = conversation_id
            await EvaluationRunService.record_candidate_attempt(
                run_id=run_id,
                ownership=ownership,
                outcome=EvaluationCandidateAttemptUpdate(
                    attempt_id=attempt.id,
                    status="completed",
                    conversation_id=conversation_id,
                    candidate_answer=turn_answers[-1],
                ),
            )
        elif attempt.status != "completed":
            return
        else:
            try:
                turn_answers = await _candidate_turn_answers(attempt, turn_count=len(question.turns))
            except BatchJobClaimLost:
                raise
            except Exception as exc:  # noqa: BLE001 - fail only the judge work item
                logger.warning(
                    f"Judge input lookup failed for {attempt.id}", event="evals.judge_input_failed", exc_info=True
                )
                for judge in judge_attempts:
                    if judge.status in {"pending", "running"}:
                        await record_judge_failure(judge, exc)
                return

        return partial(score_candidate, question, attempt, judge_attempts, turn_answers)

    async def score_candidate(question: Any, attempt: Any, judges: list[Any], answers: list[str]) -> None:
        for judge in judges:
            if judge.status in {"pending", "running"}:
                await execute_judge(question, attempt, judge, answers)

    return execute_candidate


async def _evaluation_work_items(
    pending_items: list[PendingJobItem], run_id: str, work_contexts: EvaluationWorkContexts | None
):
    candidate_attempt_ids: list[str] = []
    judge_attempt_ids: list[str] = []
    parsed_items: list[tuple[PendingJobItem, str, str]] = []
    for item in pending_items:
        item_type, attempt_id = evaluation_work_item(item)
        parsed_items.append((item, item_type, attempt_id))
        (candidate_attempt_ids if item_type == "candidate_attempt_id" else judge_attempt_ids).append(attempt_id)

    if work_contexts is None:
        work_contexts = await EvaluationRunService.get_work_item_contexts(
            run_id=run_id,
            candidate_attempt_ids=candidate_attempt_ids,
            judge_attempt_ids=judge_attempt_ids,
        )
    candidate_contexts, judge_contexts = work_contexts
    if set(candidate_attempt_ids) - candidate_contexts.keys() or set(judge_attempt_ids) - judge_contexts.keys():
        raise ValueError("Evaluation job references an attempt outside its run")
    return parsed_items, candidate_contexts, judge_contexts


async def process_evaluation_run_job(
    *,
    job_id: str,
    request_payload: Mapping[str, object],
    budget_context: Mapping[str, object] | None,
    tenant_id: str,
    user_id: str | None,
) -> None:
    """Execute persisted eval work under the existing batch-job lease."""
    model_policy_overlay = require_runtime_model_policy_overlay(request_payload, owner="evaluation run job")
    config = request_payload
    run_id = config.get("run_id")

    ownership = await mark_processing(job_id)
    if ownership is None:
        return

    try:
        principal_payload = config.get("principal")
        if (
            not isinstance(run_id, str)
            or not isinstance(user_id, str)
            or not isinstance(principal_payload, dict)
            or not isinstance(budget_context, dict)
        ):
            raise ValueError("Evaluation job metadata is incomplete")
        principal = AuthenticatedPrincipal.model_validate(
            {
                **principal_payload,
                "runtime_budget_context": BudgetContext.model_validate(budget_context),
                "runtime_run_budget": await EvaluationRunService.get_run_budget(run_id=run_id),
            }
        )
        if principal.tenant_name != tenant_id or principal.user_id != user_id:
            raise ValueError("Evaluation job principal does not match its tenant and owner")

        async def process_pending_work() -> bool:
            """Bound candidate and scoring stages independently, with a bounded handoff and owned writes."""
            setup = await load_evaluation_run_setup(run_id)
            judge_queue: asyncio.Queue[Callable[[], Awaitable[None]]] = asyncio.Queue(
                maxsize=EVALUATION_JUDGE_CONCURRENCY_LIMIT
            )

            async def score_pending() -> None:
                async for score in queue_items(judge_queue):
                    try:
                        await score()
                    finally:
                        judge_queue.task_done()

            judges = [asyncio.create_task(score_pending()) for _ in range(EVALUATION_JUDGE_CONCURRENCY_LIMIT)]
            in_flight: set[asyncio.Task[None]] = set()
            claimed_through: int | None = None
            claiming = True
            drained: asyncio.Task[None] | None = None
            try:
                while claiming or in_flight:
                    open_slots = EVALUATION_CANDIDATE_CONCURRENCY_LIMIT - len(in_flight)
                    if claiming and open_slots:
                        if await EvaluationRunService.run_cancelled(run_id=run_id):
                            claiming = False
                        else:
                            pending_items, work_contexts = await read_evaluation_work_page(
                                job_id=job_id,
                                run_id=run_id,
                                limit=open_slots,
                                after_index=claimed_through,
                            )
                            if claimed_through is None and not pending_items:
                                raise ValueError("Evaluation job has no pending work items")
                            claiming = len(pending_items) == open_slots
                            for item in pending_items:
                                claimed_through = item.index
                                in_flight.add(
                                    asyncio.create_task(
                                        execute_evaluation_run(
                                            run_id=run_id,
                                            current_user=principal,
                                            pending_items=[item],
                                            ownership=ownership,
                                            setup=setup,
                                            work_contexts=work_contexts,
                                            judge_queue=judge_queue,
                                        )
                                    )
                                )
                    if in_flight:
                        done, _ = await asyncio.wait([*in_flight, *judges], return_when=asyncio.FIRST_COMPLETED)
                        for task in done:
                            task.result()
                        in_flight.difference_update(done)
                drained = asyncio.create_task(judge_queue.join())
                done, _ = await asyncio.wait([drained, *judges], return_when=asyncio.FIRST_COMPLETED)
                for task in done:
                    task.result()
            finally:
                remaining = [*in_flight, *judges, *([drained] if drained is not None else [])]
                for task in remaining:
                    task.cancel()
                await asyncio.gather(*remaining, return_exceptions=True)
            # The draft receipt belongs to the run, outside any settled candidate or judge turn.
            if preview_plan(setup.saved_configuration) is not None:
                await publish_preview(run_id)
            return await EvaluationRunService.close_cancelled_run(run_id=run_id, ownership=ownership)

        await set_request_tool_context(current_user=principal, credentials=None)
        with runtime_model_policy_overlay_scope(model_policy_overlay):
            cancelled = await run_with_processing_lease(process_pending_work(), ownership)
        if not cancelled and not await mark_completed(ownership):
            raise BatchJobClaimLost(f"Evaluation worker lost ownership before completing batch job {job_id!r}")
    except asyncio.CancelledError:
        job = await get_status(job_id)
        if isinstance(run_id, str) and isinstance(user_id, str) and job is not None and job.get("status") == "failed":
            await EvaluationRunService.fail_run(
                run_id=run_id,
                job_id=job_id,
                error="Evaluation worker stopped before the run completed.",
                failed_claim_generation=ownership.generation,
            )
        raise
    except BatchJobClaimLost:
        raise
    except Exception as exc:  # noqa: BLE001 - terminalize only orchestration failures
        error = redact_text(f"{type(exc).__name__}: {exc}", max_chars=500)
        if isinstance(run_id, str) and isinstance(user_id, str):
            await EvaluationRunService.fail_run(
                run_id=run_id,
                job_id=job_id,
                error=error,
                ownership=ownership,
            )

            await publish_preview(run_id)
        else:
            await mark_failed(ownership, error)
        raise
    finally:
        clear_context()


router.include_router(question_sets_router)


async def queue_evaluation_run(
    request: EvaluationRunCreateRequest, *, principal: AuthenticatedPrincipal, idempotency_key: str
) -> str:
    """Validate every candidate, including configuration overrides, and queue the run; returns its ID.

    ``principal`` is the execution principal the run's provider calls are admitted against. Repeating
    ``idempotency_key`` with the same request returns the same run.
    """
    await validate_run_agent(request.agent_id)
    request, question_set_ids, snapshot_questions = await run_again_questions(request)
    configurations, judge_overrides, lineage, saved_configuration = await run_again_configurations(request)
    judge_agent_id, judge = await evaluation_judge_config(request.judge, principal=principal)
    await require_runnable_evaluation_models(
        principal.tenant_name,
        principal=principal,
        candidate_model_ids=[candidate.model_id for candidate in request.candidates],
        judge_model_ids=[judge.model_id],
    )
    configurations = await candidate_config.resolve_launched_candidates(
        request, configurations, principal, (question_set_ids, snapshot_questions)
    )
    try:
        run_id = await EvaluationRunService.create_run(
            name=request.name,
            repeat_questions=request.trials_per_question,
            question_set_ids=question_set_ids,
            snapshot_questions=snapshot_questions,
            source_evaluation=lineage,
            record_agent_configuration=True,
            agent_configuration=saved_configuration,
            agent_id=request.agent_id,
            candidates=configurations,
            judge_agent_id=judge_agent_id,
            judge=EvaluationModelConfig(
                model_id=judge.model_id, reasoning=judge.reasoning, request_overrides=judge_overrides
            ),
            max_cost_usd=Decimal(request.max_cost_usd) if request.max_cost_usd is not None else None,
            execution_principal=principal,
            idempotency_key=idempotency_key,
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
    except ValueError as exc:
        raise ApiError(409, ErrorCode.EVALUATION_RUN_REQUEST_INVALID, str(exc)) from exc
    return run_id


@router.post("/runs", response_model=EvaluationRunResponse, status_code=202)
async def create_evaluation_run(
    request: EvaluationRunCreateRequest,
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128),
    current_user: AuthenticatedPrincipal = _RUN_USER,
) -> EvaluationRunResponse:
    """Queue every question against the selected agent with each candidate's model and overrides."""
    _require_unpadded_key(idempotency_key)
    run_id = await queue_evaluation_run(
        request,
        principal=await get_execution_principal(http_request, current_user),
        idempotency_key=idempotency_key,
    )
    run = await EvaluationRunService.get_run(run_id=run_id)
    if run is None:
        raise RuntimeError(f"Evaluation run '{run_id}' disappeared after queueing")
    return await evaluation_run_response(run)


@router.post("/runs/preflight", response_model=EvaluationRunPreflightResponse)
async def preflight_evaluation_run(
    request: EvaluationRunCreateRequest,
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    current_user: AuthenticatedPrincipal = _RUN_USER,
) -> EvaluationRunPreflightResponse:
    """Show the planned slots and enforced budget headroom before anything is queued."""
    return await evaluation_run_preflight(request, await get_execution_principal(http_request, current_user))


async def evaluation_run_preflight(
    request: EvaluationRunCreateRequest, current_user: AuthenticatedPrincipal
) -> EvaluationRunPreflightResponse:
    """Every check queueing ``request`` makes, without queueing it: the planned slots and budget headroom."""
    await validate_run_agent(request.agent_id)
    request, question_set_ids, snapshot_questions = await run_again_questions(request)
    _judge_agent_id, judge = await evaluation_judge_config(request.judge, principal=current_user)
    await require_runnable_evaluation_models(
        current_user.tenant_name,
        principal=current_user,
        candidate_model_ids=[candidate.model_id for candidate in request.candidates],
        judge_model_ids=[judge.model_id],
    )
    try:
        configurations, _, lineage, saved_configuration = await run_again_configurations(request)
        configurations = await candidate_config.resolve_run_candidates(request, configurations, current_user)
        expected = (
            saved_configuration["fingerprint"]
            if saved_configuration is not None
            else (lineage.get("source_config_fingerprint") if lineage is not None else None)
        )
        if expected is not None:
            await require_configuration_fingerprint(
                request.agent_id, current_user.user_id, expected, snapshot=saved_configuration is not None
            )
        question_count = (
            len(snapshot_questions)
            if snapshot_questions is not None
            else await EvaluationRunService.count_questions(question_set_ids=question_set_ids)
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
    except ValueError as exc:
        raise ApiError(409, ErrorCode.EVALUATION_RUN_REQUEST_INVALID, str(exc)) from exc
    slots = question_count * len(request.candidates) * request.trials_per_question
    return EvaluationRunPreflightResponse(
        candidate_slots=slots,
        judge_slots=slots,
        judge=evaluation_judge_response(judge),
        max_cost_usd=Decimal(request.max_cost_usd) if request.max_cost_usd is not None else None,
        **await _monthly_budget_fields(current_user),
        **await candidate_config.preflight_tool_effects(
            request.agent_id, configurations, (question_set_ids, snapshot_questions)
        ),
    )


@router.get("/runs", response_model=EvaluationRunListResponse)
async def list_evaluation_runs(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0, le=0, description="Deprecated; use cursor-based pagination."),
    cursor: str | None = Query(None, min_length=1, max_length=2048, description="next_cursor of the previous page"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationRunListResponse:
    """Newest first; continue with next_cursor (the same cursors as ``/runs/page``)."""
    require_user_principal(current_user, detail="Evaluation runs require a user principal.")
    context = evaluation_page_context(current_user, "evaluation-runs")
    try:
        after = decode_timestamptz_cursor(cursor, context=context, field="created_at") if cursor is not None else None
    except ValueError as exc:
        raise ApiError(400, ErrorCode.INVALID_LISTING_CURSOR, str(exc)) from exc
    runs, total = await EvaluationRunService.list_runs(limit=limit + 1, after=after)
    next_cursor = None
    if len(runs) > limit:
        anchor = runs[limit - 1]
        next_cursor = encode_timestamp_cursor(anchor.created_at, anchor.id, context=context, field="created_at")
    return EvaluationRunListResponse(
        runs=[_evaluation_run_list_item_response(run) for run in runs[:limit]],
        total=total,
        limit=limit,
        offset=0,
        has_more=next_cursor is not None,
        next_cursor=next_cursor,
    )


@router.get("/runs/page", response_model=EvaluationRunPageResponse)
async def page_evaluation_runs(
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=4096)] = None,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationRunPageResponse:
    """Continue immutable creation order; new runs are picked up by refreshing page one."""
    require_user_principal(current_user, detail="Evaluation runs require a user principal.")
    context = evaluation_page_context(current_user, "evaluation-runs")
    try:
        after = decode_timestamptz_cursor(cursor, context=context, field="created_at") if cursor is not None else None
    except ValueError as exc:
        raise ApiError(400, ErrorCode.INVALID_LISTING_CURSOR, str(exc)) from exc
    runs, _ = await EvaluationRunService.list_runs(limit=limit + 1, after=after, include_total=False)
    next_cursor = None
    if len(runs) > limit:
        anchor = runs[limit - 1]
        next_cursor = encode_timestamp_cursor(anchor.created_at, anchor.id, context=context, field="created_at")
    return EvaluationRunPageResponse(
        items=[_evaluation_run_list_item_response(run) for run in runs[:limit]], next_cursor=next_cursor
    )


@router.get("/runs/{run_id}", response_model=EvaluationRunResponse)
async def get_evaluation_run(
    run_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationRunResponse:
    return await evaluation_run_response(await require_tenant_evaluation_run(run_id, current_user))


@router.post("/runs/{run_id}/cancel", response_model=EvaluationRunResponse)
async def cancel_evaluation_run(
    run_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = _RUN_USER,
) -> EvaluationRunResponse:
    """Stop a queued or running run and keep everything it has already produced.

    Any user of the tenant may cancel any run. Slots not yet started become ``not_run`` and are never sent.
    In-flight candidate and judge chats are cancelled through the conversation cancellation path; their worker
    records each outcome. A cancelled run is final: cancelling it again returns it unchanged, and every rerun is
    refused.
    """
    return await _cancel_evaluation_run_for_user(run_id, current_user)


async def _cancel_evaluation_run_for_user(run_id: str, current_user: AuthenticatedPrincipal) -> EvaluationRunResponse:
    await require_tenant_evaluation_run(run_id, current_user)
    try:
        conversation_ids = await EvaluationRunService.cancel_run(run_id=run_id)
    except ValueError as exc:
        raise ApiError(409, ErrorCode.EVALUATION_CANCEL_CONFLICT, str(exc)) from exc
    await bounded_gather(
        *(
            cancel_evaluation_chat(conversation_id, tenant=current_user.tenant_name)
            for conversation_id in conversation_ids
        )
    )

    await publish_preview(run_id)
    return await evaluation_run_response(await require_tenant_evaluation_run(run_id, current_user))


@router.post("/runs/{run_id}/rerun-failed/preflight", response_model=EvaluationBulkActionPreflightResponse)
async def preflight_evaluation_rerun_failed(
    request: EvaluationRerunFailedRequest,
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    run_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = _RUN_USER,
) -> EvaluationBulkActionPreflightResponse:
    """Count the slots a rerun-failed would rerun now and show the headroom they would be admitted in."""
    run = await require_tenant_evaluation_run(run_id, current_user, allow_skill_preview=False)
    current_user = await get_execution_principal(http_request, current_user)
    sources = failed_candidate_attempts(run.questions, include_unknown=request.include_unknown)
    return await _bulk_action_preflight(
        run, current_user, kind="rerun_failed", count=len(sources), judge=run_judge(run)
    )


@router.post("/runs/{run_id}/rerun-failed", response_model=EvaluationBulkActionResponse, status_code=202)
async def rerun_failed_evaluation_attempts(
    request: EvaluationRerunFailedRequest,
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128),
    run_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = _RUN_USER,
) -> EvaluationBulkActionResponse:
    """Queue a new attempt and judge for every current execution failure or answer judged wrong.

    Only the latest candidate and its latest judge determine quality failures; that judge must be completed.
    Unknown candidate outcomes are included unless ``include_unknown`` is false.

    The caller funds the new attempts. Refused with 409 while the run is processing a job (another rerun, bulk or
    single) or once it is cancelled, and with 422 when a budget the attempts are admitted against has nothing left.
    """
    run = await require_tenant_evaluation_run(run_id, current_user, allow_skill_preview=False)
    _require_unpadded_key(idempotency_key)
    current_user = await get_execution_principal(http_request, current_user)

    async def admit(sources: list[Any]) -> None:
        await _require_runnable_candidate_reruns(run, sources, current_user, request)
        require_bulk_action_headroom(
            await _bulk_action_preflight(
                run, current_user, kind="rerun_failed", count=len(sources), judge=run_judge(run)
            )
        )

    try:
        attempt_ids = await EvaluationRunService.rerun_failed(
            run_id=run_id,
            include_unknown=request.include_unknown,
            admit=admit,
            execution_principal=current_user,
            idempotency_key=idempotency_key,
        )
    except ValueError as exc:
        raise ApiError(409, ErrorCode.EVALUATION_RERUN_CONFLICT, str(exc)) from exc
    return EvaluationBulkActionResponse(
        run_id=run_id, kind="rerun_failed", count=len(attempt_ids), attempt_ids=attempt_ids
    )


@router.post("/runs/{run_id}/rejudge/preflight", response_model=EvaluationBulkActionPreflightResponse)
async def preflight_evaluation_rejudge(
    request: EvaluationRejudgeRequest,
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    run_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = _RUN_USER,
) -> EvaluationBulkActionPreflightResponse:
    """Count the attempts a re-judge would judge again now and show the headroom they would be admitted in."""
    run = await require_tenant_evaluation_run(run_id, current_user, allow_skill_preview=False)
    current_user = await get_execution_principal(http_request, current_user)
    targets = rejudge_candidate_attempts(run.questions, only_verdict=request.only_verdict)
    judge = _rejudge_config(run, request)
    return await _bulk_action_preflight(run, current_user, kind="rejudge", count=len(targets), judge=judge)


@router.post("/runs/{run_id}/rejudge", response_model=EvaluationBulkActionResponse, status_code=202)
async def rejudge_evaluation_attempts(
    request: EvaluationRejudgeRequest,
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128),
    run_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = _RUN_USER,
) -> EvaluationBulkActionResponse:
    """Queue, as one job, a new judge attempt for every completed latest attempt, or only those with a verdict.

    ``judge`` overrides the run's judge for these judge attempts only; each records the judge it dispatches with.
    The caller funds them. Refused like rerun-failed.
    """
    run = await require_tenant_evaluation_run(run_id, current_user, allow_skill_preview=False)
    _require_unpadded_key(idempotency_key)
    current_user = await get_execution_principal(http_request, current_user)
    judge = _rejudge_config(run, request)

    async def admit(targets: list[Any]) -> None:
        await require_runnable_evaluation_models(
            current_user.tenant_name,
            principal=current_user,
            candidate_model_ids=[],
            judge_model_ids=[judge.model_id],
        )
        require_bulk_action_headroom(
            await _bulk_action_preflight(run, current_user, kind="rejudge", count=len(targets), judge=judge)
        )

    try:
        judge_attempt_ids = await EvaluationRunService.rejudge(
            run_id=run_id,
            judge=judge,
            only_verdict=request.only_verdict,
            admit=admit,
            execution_principal=current_user,
            idempotency_key=idempotency_key,
        )
    except ValueError as exc:
        raise ApiError(409, ErrorCode.EVALUATION_REJUDGE_CONFLICT, str(exc)) from exc
    return EvaluationBulkActionResponse(
        run_id=run_id, kind="rejudge", count=len(judge_attempt_ids), attempt_ids=judge_attempt_ids
    )


@router.post(
    "/runs/{run_id}/candidate-attempts/{attempt_id}/rerun", response_model=EvaluationRunResponse, status_code=202
)
async def rerun_evaluation_candidate_attempt(
    request: EvaluationRerunRequest = Body(default_factory=EvaluationRerunRequest),
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128),
    run_id: str = Path(..., min_length=1),
    attempt_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = _RUN_USER,
) -> EvaluationRunResponse:
    """Queue a new attempt and judge of one candidate attempt, refused like rerun-failed."""
    run = await require_tenant_evaluation_run(run_id, current_user, allow_skill_preview=False)
    _require_unpadded_key(idempotency_key)
    current_user = await get_execution_principal(http_request, current_user)
    source = next(
        (attempt for question in run.questions for attempt in question.candidate_attempts if attempt.id == attempt_id),
        None,
    )
    if source is None:
        raise ApiError(
            404, ErrorCode.EVALUATION_ATTEMPT_NOT_FOUND, f"Evaluation candidate attempt '{attempt_id}' was not found"
        )
    await _require_runnable_candidate_reruns(run, [source], current_user, request)
    try:
        await EvaluationRunService.rerun_candidate_attempt(
            run_id=run_id,
            source_attempt_id=attempt_id,
            execution_principal=current_user,
            idempotency_key=idempotency_key,
        )
    except ValueError as exc:
        raise ApiError(409, ErrorCode.EVALUATION_RERUN_CONFLICT, str(exc)) from exc
    return await evaluation_run_response(await require_tenant_evaluation_run(run_id, current_user))


@router.post("/runs/{run_id}/questions/{question_id}/rerun", response_model=EvaluationRunResponse, status_code=202)
async def rerun_evaluation_question(
    request: EvaluationRerunRequest = Body(default_factory=EvaluationRerunRequest),
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128),
    run_id: str = Path(..., min_length=1),
    question_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = _RUN_USER,
) -> EvaluationRunResponse:
    """Queue a new attempt and judge for each candidate of one question, refused like rerun-failed."""
    run = await require_tenant_evaluation_run(run_id, current_user, allow_skill_preview=False)
    _require_unpadded_key(idempotency_key)
    current_user = await get_execution_principal(http_request, current_user)
    question = next((item for item in run.questions if item.id == question_id), None)
    if question is None:
        raise ApiError(
            404, ErrorCode.EVALUATION_QUESTION_NOT_FOUND, f"Evaluation question '{question_id}' was not found"
        )
    await _require_runnable_candidate_reruns(
        run, [attempt for attempt in question.candidate_attempts if attempt.attempt_number == 1], current_user, request
    )
    try:
        await EvaluationRunService.rerun_question(
            run_id=run_id,
            question_id=question_id,
            execution_principal=current_user,
            idempotency_key=idempotency_key,
        )
    except ValueError as exc:
        raise ApiError(409, ErrorCode.EVALUATION_RERUN_CONFLICT, str(exc)) from exc
    return await evaluation_run_response(await require_tenant_evaluation_run(run_id, current_user))


@router.post(
    "/runs/{run_id}/judge-attempts/{judge_attempt_id}/rerun", response_model=EvaluationRunResponse, status_code=202
)
async def rerun_evaluation_judge_attempt(
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128),
    run_id: str = Path(..., min_length=1),
    judge_attempt_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = _RUN_USER,
) -> EvaluationRunResponse:
    run = await require_tenant_evaluation_run(run_id, current_user, allow_skill_preview=False)
    _require_unpadded_key(idempotency_key)
    current_user = await get_execution_principal(http_request, current_user)
    judge = next(
        (
            judge
            for question in run.questions
            for attempt in question.candidate_attempts
            for judge in attempt.judge_attempts
            if judge.id == judge_attempt_id
        ),
        None,
    )
    if judge is None:
        raise ApiError(
            404,
            ErrorCode.EVALUATION_JUDGE_ATTEMPT_NOT_FOUND,
            f"Evaluation judge attempt '{judge_attempt_id}' was not found",
        )
    await require_runnable_evaluation_models(
        current_user.tenant_name,
        principal=current_user,
        candidate_model_ids=[],
        judge_model_ids=[run.judge_model_id],
    )
    try:
        await EvaluationRunService.rerun_judge_attempt(
            run_id=run_id,
            source_judge_attempt_id=judge_attempt_id,
            execution_principal=current_user,
            idempotency_key=idempotency_key,
        )
    except ValueError as exc:
        raise ApiError(409, ErrorCode.EVALUATION_REJUDGE_CONFLICT, str(exc)) from exc
    return await evaluation_run_response(await require_tenant_evaluation_run(run_id, current_user))


@router.get("/runs/{run_id}/report", response_model=EvaluationRunReportResponse)
async def get_evaluation_run_report(
    run_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationRunReportResponse:
    run = await require_tenant_evaluation_run(run_id, current_user)
    report = (await EvaluationRunService.get_reports([run]))[run.id]
    return evaluation_run_report_response(run, report, await _run_budget_response(run, current_user.tenant_name))


@router.post("/{agent_id}/chat")
async def chat_with_agent_for_eval(
    request: BaseAgentRequest,
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    agent_id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = _CHAT_USER,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> Any:
    """Run one user-authorized evaluation turn through the ordinary chat executor."""
    current_user = await get_execution_principal(http_request, current_user)
    return await execute_agent_chat(
        delivery=agent_turn_http_response,
        request=request,
        id=agent_id,
        current_user=current_user,
        credentials=credentials,
        evaluation=EvalChatContext(experiment_id=str(uuid4())),
        request_started_at=(
            http_request.scope.get(REQUEST_RECEIVED_AT_SCOPE_KEY) if http_request is not None else None
        ),
    )


router.add_api_route(
    "", list_evaluation_conversations, methods=["GET"], response_model=EvaluationConversationListResponse
)
