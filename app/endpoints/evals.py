"""Authenticated evaluation entry points over the existing chat path."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
import contextlib
from datetime import datetime, timezone
from decimal import Decimal
from functools import partial
import hashlib
import json
import re
from typing import Annotated, Any, Literal, Self, cast
from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Path, Query, Response
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    StrictStr,
    ValidationError,
    computed_field,
    field_validator,
    model_validator,
)
from starlette.requests import Request as StarletteRequest

from app.agent_start_service import execute_agent_chat
from app.endpoints.cancellation import cancel_active_runs_for_conversation
from app.endpoints.conversations import ConversationSummary, _conversation_summary_payload
from app.endpoints.detached_stream import agent_turn_http_response
from app.endpoints.eval_tool_behavior import validate_question_tool_mocks
from app.endpoints.execution_principal import get_execution_principal
from app.endpoints.principal_guards import (
    is_tenant_admin_principal,
    require_tenant_admin_principal,
    require_user_principal,
)
from app.endpoints.request_context import set_request_tool_context
from app.endpoints.shared import (
    AgentRuntimeOverrides,
    BaseAgentRequest,
    _existing_chat_response_payload,
    get_agent_registry,
)
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, security
from app.middleware.tracing_middleware import REQUEST_RECEIVED_AT_SCOPE_KEY
from config.settings import (
    AGENTFLOW_EVALUATION_CHAT_TIMEOUT_SECONDS,
    EVALUATION_CANDIDATE_CONCURRENCY_LIMIT,
)
from framework.agent_request_options import AGENT_REQUEST_MESSAGE_MAX_CHARS
from framework.batch.job_store import (
    BatchJobClaimLost,
    BatchJobOwnership,
    PendingJobItem,
    get_pending_items,
    get_status,
    mark_completed,
    mark_failed,
    mark_processing,
    run_with_processing_lease,
    save_results,
)
from framework.billing.attempt_funding import AttemptFundingEvidence
from framework.billing.provider_dispatch_attempt import (
    ProviderDispatchAttempt,
    observe_provider_dispatch_attempts,
    provider_charge_outstanding,
)
from framework.budget.context import BudgetContext
from framework.budget.funder_admission import AdmissionLimit, read_admission_headroom, read_run_headroom
from framework.budget.funder_authority import AuthorityUnavailable
from framework.budget.funder_runtime import runtime_authority
from framework.budget.run_budget import RunBudget
from framework.context.tool_context import EVALUATION_SERVICE_IDENTITY, clear_context
from framework.database.base import EXPERIMENT_ORIGIN_TYPE, is_user_visible_part
from framework.database.connection import get_async_session
from framework.database.migration_models import EvaluationQuestionSet, EvaluationRun
from framework.evals.attempt import prepare_eval_attempt
from framework.evals.calibration import JudgeReview
from framework.evals.context import EvalChatContext
from framework.evals.datasets import QuestionTurn, QuestionTurnMetadata
from framework.evals.dispatcher import eval_environment_live_tools, eval_environment_mocked_tools
from framework.evals.judge_contract import (
    EVALUATION_JUDGE_AGENT_NAME,
    EVALUATION_JUDGE_RESPONSE_FORMAT,
    EVALUATION_JUDGE_ROLE,
    EvaluationJudgeContract,
    capture_judge_contract,
)
from framework.evals.judge_input import (
    JUDGE_INSTRUCTIONS,
    JudgeTurn,
    build_judge_message,
    curated_judge_trace,
    judge_context,
    tool_requirement_failures,
)
from framework.evals.judge_reviews import (
    JudgeReviewConflict,
    JudgeReviewInput,
    JudgeReviewNotFound,
    RunJudgeCalibration,
    RunJudgeReviews,
    get_run_judge_calibration,
    get_run_judge_reviews,
    record_judge_review,
)
from framework.evals.question_sets import (
    PackagedEvaluationQuestionSet,
    find_packaged_question_set,
    packaged_question_set_count,
    packaged_question_set_page,
)
from framework.evals.reference import eval_environment_reference_datetime, eval_environment_timezone
from framework.evals.regression import ProductRunReceipt, request_overrides_digest
from framework.evals.tool_behavior import EvaluationToolMock
from framework.evals.trials import EvaluationTrialSummary, trial_summary
from framework.execution.model_policy_snapshot import (
    require_runtime_model_policy_overlay,
    runtime_model_policy_overlay_scope,
)
from framework.execution.request_lock import RequestLockUnavailable
from framework.execution.runtime_partition import current_runtime_scope_partition
from framework.extensions.eval_environment_registry import eval_environment_registry
from framework.extensions.eval_environments import EvalEnvironmentAttemptRequest, EvalEnvironmentError
from framework.listing_cursor import decode_timestamp_cursor, encode_timestamp_cursor
from framework.llm.llm_config import LLMGenerationConfig
from framework.llm.model_registry import (
    JsonSchemaModelId,
    SupportedModelId,
    get_model_spec,
    is_supported_model,
)
from framework.llm.reasoning import (
    ReasoningConfig,
    ReasoningNotSupportedError,
    agent_turn_reasoning,
    reasoning_config_label,
    resolve_reasoning,
)
from framework.logging.enhanced_logger import get_logger
from framework.models.evaluation_configuration import EvaluationAgentConfiguration, EvaluationConfigurationSummary
from framework.models.evaluation_lab import EvaluationLabRunLink
from framework.models.system_prompt_provenance import SystemPromptUse
from framework.security.redaction import redact_text, redact_value
from framework.services.access_control_service import ConversationAccessDenied
from framework.services.agent_chat_error_classifier import classify_agent_chat_error
from framework.services.artifact_service import ArtifactService
from framework.services.conversation_service import ConversationService
from framework.services.conversation_system_prompts import get_system_prompt_uses
from framework.services.conversation_trace_service import get_conversation_trace
from framework.services.evaluation_dataset_sources import DatasetQuestionSource, DatasetSourceChanged
from framework.services.evaluation_run_service import (
    EvaluationAttemptMetrics,
    EvaluationBulkKind,
    EvaluationCandidateAttemptUpdate,
    EvaluationJudgeAttemptUpdate,
    EvaluationModelConfig,
    EvaluationQuestionInput,
    EvaluationQuestionSetConflictError,
    EvaluationQuestionSetInput,
    EvaluationQuestionSetNotFoundError,
    EvaluationReportMetric,
    EvaluationReportMetricStatus,
    EvaluationReportMetricUnit,
    EvaluationRunListItem,
    EvaluationRunReport,
    EvaluationRunService,
    EvaluationVerdict,
    failed_candidate_attempts,
    rejudge_candidate_attempts,
    run_judge,
)
from framework.services.skill_preview_acceptance import preview_plan
from framework.services.tenant_llm_service import (
    TenantModelPolicyError,
    get_tenant_llm_service,
    resolve_model_access_availability,
)
from framework.streaming.conversation_stream_notifications import (
    capture_conversation_stream_wake_cursor,
    wait_for_conversation_stream_change,
)

router = APIRouter(prefix="/evals", tags=["Evaluations"])
logger = get_logger()

_EVALUATION_ADMISSION_MAX_ATTEMPTS = 3
_EVALUATION_ADMISSION_MAX_RETRY_DELAY_SECONDS = 5

EvaluationRunStatus = Literal["queued", "running", "completed", "failed", "cancelled"]
EvaluationCandidateAttemptStatus = Literal["pending", "running", "completed", "failed", "unknown", "not_run"]
EvaluationJudgeAttemptStatus = Literal["pending", "running", "completed", "failed", "unknown", "not_run"]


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


class EvaluationQuestionTurn(QuestionTurn):
    """One user turn of an evaluation question and the answer it should be judged against."""

    model_config = ConfigDict(extra="forbid")

    question: StrictStr
    expected_answer: StrictStr

    @field_validator("question", "expected_answer")
    @classmethod
    def validate_text(cls, value: str) -> str:
        if not value or value != value.strip():
            raise ValueError("question and expected_answer must be non-empty strings without surrounding whitespace")
        if len(value) > AGENT_REQUEST_MESSAGE_MAX_CHARS:
            raise ValueError(f"question and expected_answer cannot exceed {AGENT_REQUEST_MESSAGE_MAX_CHARS} characters")
        return value


class EvaluationSavedQuestionTurn(QuestionTurnMetadata):
    """Read stored references faithfully; historical absence is not a newly authored answer."""

    question: StrictStr
    expected_answer: StrictStr | None

    @field_validator("question")
    @classmethod
    def validate_question(cls, value: str) -> str:
        return EvaluationQuestionTurn.validate_text(value)

    @field_validator("expected_answer")
    @classmethod
    def validate_expected_answer(cls, value: str | None) -> str | None:
        if value is None or value == "":
            return value
        return EvaluationQuestionTurn.validate_text(value)


class EvaluationQuestionSetQuestionResponse(EvaluationQuestionInput):
    """Saved case data remains readable even when its environment is not registered."""

    model_config = ConfigDict(extra="forbid")

    turns: list[EvaluationQuestionTurn] = Field(..., min_length=1)


class EvaluationQuestionCreateRequest(EvaluationQuestionSetQuestionResponse):
    """New cases may only reference registered environments."""

    @field_validator("eval_environment")
    @classmethod
    def validate_eval_environment(cls, value: str | None) -> str | None:
        if value is not None:
            eval_environment_registry.require(value)
        return value


class EvaluationCandidateCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    model_id: SupportedModelId
    reasoning: ReasoningConfig
    source_candidate_position: int | None = Field(default=None, strict=True, ge=0)

    @model_validator(mode="after")
    def validate_reasoning(self) -> Self:
        if self.reasoning.mode == "budget":
            raise ValueError("Evaluation models support reasoning effort, enabled, disabled, or default")
        try:
            resolve_reasoning(self.reasoning, get_model_spec(self.model_id))
        except ReasoningNotSupportedError as exc:
            raise ValueError(str(exc)) from exc
        return self


class EvaluationJudgeCreateRequest(EvaluationCandidateCreateRequest):
    """The judge a run grades every candidate attempt with; its model must return strict JSON-schema output."""

    model_id: JsonSchemaModelId


class EvaluationJudgeResponse(BaseModel):
    """The judge model and reasoning every judge attempt of a run dispatches with, reruns included."""

    model_config = ConfigDict(extra="forbid")

    model_id: str
    reasoning: ReasoningConfig


class EvaluationRunCreateRequest(BaseModel):
    """One agent/model matrix evaluated against one or more saved question sets."""

    model_config = ConfigDict(extra="forbid")

    name: StrictStr | None = Field(default=None, min_length=1, max_length=160, pattern=r"\S")
    source_run_id: StrictStr | None = Field(
        default=None,
        min_length=1,
        pattern=r"^\S+$",
        description="Reuse source settings and questions; use_current_question_sets selects current questions.",
    )
    use_current_question_sets: bool = Field(default=False, strict=True)
    question_set_ids: list[StrictStr] = Field(..., min_length=1)
    agent_id: StrictStr
    candidates: list[EvaluationCandidateCreateRequest] = Field(..., min_length=1)
    judge: EvaluationJudgeCreateRequest | None = Field(
        default=None,
        description=(
            "The judge model and reasoning every judge attempt of this run uses, reruns included. "
            "Omit to use the evaluation judge agent's configured model and reasoning."
        ),
    )
    max_cost_usd: StrictStr | None = Field(
        default=None,
        pattern=r"^(0|[1-9][0-9]{0,6})(\.[0-9]{1,8})?$",
        description=(
            "Optional exact USD cap on every provider call this run makes, candidate and judge, including reruns. "
            "A decimal string with at most eight fractional digits. Omit to rely on the monthly caps only."
        ),
    )

    @field_validator("question_set_ids")
    @classmethod
    def validate_question_set_ids(cls, value: list[str]) -> list[str]:
        if any(not item or item != item.strip() for item in value):
            raise ValueError("question_set_ids must contain non-empty strings without surrounding whitespace")
        if len(set(value)) != len(value):
            raise ValueError("question_set_ids must not contain duplicates")
        return value

    @field_validator("agent_id")
    @classmethod
    def validate_agent_id(cls, value: str) -> str:
        if not value or value != value.strip():
            raise ValueError("agent_id must be a non-empty string without surrounding whitespace")
        return value

    @field_validator("max_cost_usd")
    @classmethod
    def validate_max_cost_usd(cls, value: str | None) -> str | None:
        if value is not None and Decimal(value) <= 0:
            raise ValueError("max_cost_usd must be greater than zero")
        return value

    @field_validator("candidates")
    @classmethod
    def validate_candidate_identities(
        cls, value: list[EvaluationCandidateCreateRequest]
    ) -> list[EvaluationCandidateCreateRequest]:
        # A candidate is a model with one exact reasoning configuration, so one
        # run can compare reasoning shapes of the same model.
        identities = {
            (
                candidate.model_id,
                candidate.reasoning.mode,
                candidate.reasoning.effort,
                candidate.reasoning.reasoning_budget_tokens,
                candidate.source_candidate_position,
            )
            for candidate in value
        }
        if len(identities) != len(value):
            raise ValueError("candidates must not repeat the same model_id with the same reasoning")
        return value


class EvaluationJudgeVerdict(BaseModel):
    model_config = ConfigDict(extra="forbid")

    verdict: Literal["pass", "fail"]
    reason: StrictStr

    @field_validator("reason")
    @classmethod
    def validate_reason(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("judge reason must not be empty")
        return value


class EvaluationJudgeTurnVerdict(EvaluationJudgeVerdict):
    """The judge's verdict on one turn of the candidate's conversation."""

    turn: int = Field(ge=1)


class _EvaluationJudgeReply(EvaluationJudgeVerdict):
    """The judge's structured reply: the conversation verdict and one verdict per turn."""

    turns: list[EvaluationJudgeTurnVerdict]

    @model_validator(mode="after")
    def validate_turns(self) -> Self:
        if [turn.turn for turn in self.turns] != list(range(1, len(self.turns) + 1)):
            raise ValueError("judge turn verdicts must number every turn once, in order")
        if (self.verdict == "pass") != all(turn.verdict == "pass" for turn in self.turns):
            raise ValueError("judge verdict must be pass exactly when every turn passes")
        return self


class EvaluationJudgeAttemptResponse(BaseModel):
    system_prompt_provenance: list[SystemPromptUse] = Field(default_factory=list)
    judge_contract: EvaluationJudgeContract | None = None
    id: str
    candidate_attempt_id: str
    judge_agent_id: str
    model_id: str = Field(description="The judge model this attempt dispatched with: the run's, or a re-judge's.")
    reasoning: ReasoningConfig = Field(description="The judge reasoning this attempt dispatched with.")
    attempt_number: int
    conversation_id: str | None
    status: EvaluationJudgeAttemptStatus
    verdict: EvaluationJudgeVerdict | None
    turn_verdicts: list[EvaluationJudgeTurnVerdict] | None = Field(
        description="The verdict on each turn of the candidate's conversation, in turn order; set with the verdict."
    )
    error: str | None
    error_category: str | None
    metrics: EvaluationAttemptMetricsResponse

    @computed_field
    @property
    def human_review_available(self) -> bool:
        return self.status == "completed" and self.verdict is not None and self.judge_contract is not None


class EvaluationCandidateAttemptResponse(BaseModel):
    system_prompt_provenance: list[SystemPromptUse] = Field(default_factory=list)
    label: str | None = None
    request_overrides_sha256: str | None = Field(
        default=None,
        pattern=r"^[a-f0-9]{64}$",
        description="Digest of the persisted per-call settings, including explicit null; absent on older exports.",
    )
    id: str
    question_id: str
    agent_id: str
    model_id: str | None
    reasoning: ReasoningConfig
    candidate_position: int
    attempt_number: int
    conversation_id: str | None
    candidate_answer: str | None = Field(description="The candidate's final answer to the question's last turn.")
    status: EvaluationCandidateAttemptStatus
    error: str | None
    error_category: str | None
    failed_turn: int | None = Field(
        description="The 1-based turn whose chat failed, timed out or was cancelled; null unless the worker failed it."
    )
    metrics: EvaluationAttemptMetricsResponse
    judge_attempts: list[EvaluationJudgeAttemptResponse]


class EvaluationQuestionResponse(BaseModel):
    id: str
    position: int
    scenario_id: str | None
    turns: list[EvaluationSavedQuestionTurn]
    eval_environment: str | None
    tool_mocks: list[EvaluationToolMock] = Field(default_factory=list)
    tool_effects_mode: Literal["live", "isolated"] | None = Field(default=None, exclude_if=lambda value: value is None)
    candidate_attempts: list[EvaluationCandidateAttemptResponse]


class EvaluationBulkActivityResponse(BaseModel):
    """The bulk job the run is processing: ``enqueued`` work items, ``done`` of them finished.

    A rerun-failed item is one candidate attempt and its judge; a re-judge item is one judge attempt.
    """

    model_config = ConfigDict(extra="forbid")

    kind: EvaluationBulkKind
    enqueued: int
    done: int


class EvaluationRunResponse(BaseModel):
    name: str | None = None
    is_skill_preview: bool = False
    source_evaluation: EvaluationLabRunLink | None = None
    trial_summary: EvaluationTrialSummary | None = None
    agent_configuration: EvaluationConfigurationSummary | None = None
    id: str
    owner_user_id: str = Field(description="Canonical principal ID of the tenant member who launched the run.")
    status: EvaluationRunStatus
    created_at: datetime
    updated_at: datetime
    question_set_ids: list[str]
    max_cost_usd: Decimal | None
    judge: EvaluationJudgeResponse
    activity: EvaluationBulkActivityResponse | None = Field(
        description="The bulk rerun or re-judge the run is processing; null when it is processing none."
    )
    questions: list[EvaluationQuestionResponse]


class EvaluationBudgetLimitResponse(BaseModel):
    """A cap and its admission counter.

    ``settled_usd`` is exact charges only. ``held_usd`` is retained holds on calls
    that were admitted and have no exact charge yet, so money may have moved; it
    is never a cost. ``remaining_usd`` is the cap less both.
    """

    model_config = ConfigDict(extra="forbid")

    cap_usd: Decimal
    settled_usd: Decimal
    held_usd: Decimal
    remaining_usd: Decimal


class EvaluationRunBudgetResponse(BaseModel):
    """The run cap's live counter; ``limit`` is null (unknown, never zero) while it cannot be read."""

    model_config = ConfigDict(extra="forbid")

    status: Literal["available", "unavailable"]
    unavailable_reason: str | None
    limit: EvaluationBudgetLimitResponse | None


class EvaluationRunPreflightResponse(BaseModel):
    """What a run would dispatch and the enforced limits each provider call is admitted against.

    Slots are agent turns; each can make several provider calls. Without
    ``max_cost_usd`` the run draws on these monthly limits until they deny;
    with it, every call is also admitted against that run cap.
    """

    model_config = ConfigDict(extra="forbid")

    candidate_slots: int
    judge_slots: int
    judge: EvaluationJudgeResponse
    max_cost_usd: Decimal | None
    budget_status: Literal["available", "unavailable"]
    budget_unavailable_reason: str | None
    shared_budget: EvaluationBudgetLimitResponse | None
    user_budget: EvaluationBudgetLimitResponse | None


class EvaluationRerunFailedRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    include_unknown: StrictBool = Field(
        default=True,
        description="Also rerun slots whose latest attempt is unknown: it may have reached its provider and spent.",
    )


class EvaluationRejudgeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    judge: EvaluationJudgeCreateRequest | None = Field(
        default=None,
        description="The judge for these judge attempts only; omit to use the run's judge. The run's judge is kept.",
    )
    only_verdict: EvaluationVerdict | None = Field(
        default=None,
        description="Re-judge only attempts whose latest verdict is this; omit to re-judge every completed attempt.",
    )


class EvaluationBulkActionResponse(BaseModel):
    """What one bulk request queued as a single job on the run."""

    model_config = ConfigDict(extra="forbid")

    run_id: str
    kind: EvaluationBulkKind
    count: int
    attempt_ids: list[str] = Field(
        description="New candidate attempts (each with its judge) for rerun_failed; new judge attempts for rejudge."
    )


class EvaluationBulkActionPreflightResponse(BaseModel):
    """How many attempts a bulk request would queue now, the judge they use, and the headroom they are admitted in.

    The bulk request is refused when a limit cannot be read, has nothing left, or has less left than
    ``projected_cost_usd``. Every provider call it queues is still admitted against these limits when dispatched.
    """

    model_config = ConfigDict(extra="forbid")

    kind: EvaluationBulkKind
    count: int
    judge: EvaluationJudgeResponse
    projected_cost_usd: Decimal | None = Field(
        description=(
            "count times this run's mean exact cost per item so far (a candidate attempt with its judge for "
            "rerun_failed, a judge attempt for rejudge). A projection, never spend; null until such an item of the "
            "run has an exact cost."
        )
    )
    max_cost_usd: Decimal | None
    run_budget: EvaluationRunBudgetResponse | None
    budget_status: Literal["available", "unavailable"]
    budget_unavailable_reason: str | None
    shared_budget: EvaluationBudgetLimitResponse | None
    user_budget: EvaluationBudgetLimitResponse | None


class EvaluationReportMetricResponse(BaseModel):
    """One report value and the attempts it covers.

    ``partial`` means some attempts have no known measure: ``value`` aggregates the ``covered_attempts`` only (never
    a hold or an estimate for the others) and ``reason`` counts the rest by cause. ``incomplete`` means no covered
    attempt executed, so ``value`` is null.
    """

    model_config = ConfigDict(extra="forbid")

    value: float | None
    unit: EvaluationReportMetricUnit
    status: EvaluationReportMetricStatus
    numerator: float | None
    denominator: int | None
    covered_attempts: int = Field(
        description="Attempts whose measure is known and included in value; judged attempts for judge metrics."
    )
    total_attempts: int = Field(description="Attempts the metric is about, covered or not.")
    provenance: Literal["judge_verdicts", "execution_metrics", "usage_ledger"]
    reason: str | None


class EvaluationAttemptTokensResponse(BaseModel):
    """Tokens from the attempt's usage-ledger rows; every count is null while any of its provider calls is unsettled.

    ``cached`` and ``reasoning`` are parts of ``input`` and ``output``; ``total`` is ``input + output``.
    """

    model_config = ConfigDict(extra="forbid")

    status: Literal["available", "incomplete"]
    reason: str | None
    input: int | None
    output: int | None
    cached: int | None
    reasoning: int | None
    total: int | None


class EvaluationAttemptMetricsResponse(BaseModel):
    """Measures of one candidate or judge attempt, each read from that attempt's own conversation."""

    model_config = ConfigDict(extra="forbid")

    cost: EvaluationReportMetricResponse = Field(
        description=(
            "Exact settled USD from the usage ledger. Incomplete, with a null value, while the attempt is unfinished "
            "or any provider call it made has no settled charge; available at 0 only when nothing was charged."
        )
    )
    held_usd: Decimal | None = Field(
        description=(
            "Admission holds still retained on this attempt's unsettled provider calls: money may have moved, up to "
            "this amount. It is never a cost. Null when nothing is held."
        )
    )
    execution_time: EvaluationReportMetricResponse = Field(
        description="Root agent execution time excluding approval waits, in seconds."
    )
    approval_wait: EvaluationReportMetricResponse
    waiting_for_user: bool = Field(description="A conversation run is waiting for user input or approval.")
    tokens: EvaluationAttemptTokensResponse
    llm_calls: int = Field(description="Provider calls armed for the attempt, whatever their outcome.")
    tool_calls: int = Field(description="Tool requests recorded in the attempt's conversation.")
    started_at: datetime | None = Field(description="When the attempt's conversation run started.")
    completed_at: datetime | None = Field(description="When its conversation run finished; null until then.")


class EvaluationRunListItemResponse(BaseModel):
    name: str | None = None
    agent_ids: list[str] = Field(default_factory=list)
    model_ids: list[str] = Field(default_factory=list)
    id: str
    owner_user_id: str = Field(description="Canonical principal ID of the tenant member who launched the run.")
    status: EvaluationRunStatus
    created_at: datetime
    updated_at: datetime
    question_set_ids: list[str]
    max_cost_usd: Decimal | None
    judge: EvaluationJudgeResponse
    source_evaluation: EvaluationLabRunLink | None = None
    first_question: str | None
    question_count: int
    candidate_attempt_count: int
    completed_candidate_attempt_count: int = Field(
        ge=0,
        description="Agent attempts whose execution completed; excludes queued, running and unsuccessful attempts.",
    )
    total_cost: EvaluationReportMetricResponse
    total_execution_time: EvaluationReportMetricResponse


class EvaluationRunListResponse(BaseModel):
    runs: list[EvaluationRunListItemResponse]
    total: int
    limit: int
    offset: int
    has_more: bool


class EvaluationRunPageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[EvaluationRunListItemResponse]
    next_cursor: str | None


class EvaluationCandidateReportResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    candidate_position: int
    agent_id: str
    model_id: str | None
    reasoning: ReasoningConfig
    planned_attempts: int
    eligible_attempts: int
    scored_attempts: int
    passed_attempts: int
    failed_attempts: int
    planned_task_success: EvaluationReportMetricResponse
    conditional_accuracy: EvaluationReportMetricResponse
    scoring_coverage: EvaluationReportMetricResponse
    cost: EvaluationReportMetricResponse
    latency: EvaluationReportMetricResponse
    tokens: EvaluationReportMetricResponse


class EvaluationQuestionReportResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    question_id: str
    position: int
    total_cost: EvaluationReportMetricResponse
    total_execution_time: EvaluationReportMetricResponse


class EvaluationRunReportResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    run_id: str
    status: EvaluationRunStatus
    planned_attempts: int
    eligible_attempts: int
    total_cost: EvaluationReportMetricResponse
    max_cost_usd: Decimal | None
    judge: EvaluationJudgeResponse
    scoring_judges: list[EvaluationJudgeResponse]
    run_budget: EvaluationRunBudgetResponse | None
    total_execution_time: EvaluationReportMetricResponse
    questions: list[EvaluationQuestionReportResponse]
    candidates: list[EvaluationCandidateReportResponse]


def _evaluation_attempt_metrics_response(metrics: EvaluationAttemptMetrics) -> EvaluationAttemptMetricsResponse:
    tokens = metrics.tokens
    return EvaluationAttemptMetricsResponse(
        cost=_evaluation_report_metric_response(metrics.cost),
        held_usd=metrics.held_usd,
        execution_time=_evaluation_report_metric_response(metrics.execution_time),
        approval_wait=_evaluation_report_metric_response(metrics.approval_wait),
        waiting_for_user=metrics.waiting_for_user,
        tokens=EvaluationAttemptTokensResponse(
            status=tokens.status,
            reason=tokens.reason,
            input=tokens.input,
            output=tokens.output,
            cached=tokens.cached,
            reasoning=tokens.reasoning,
            total=tokens.total,
        ),
        llm_calls=metrics.llm_calls,
        tool_calls=metrics.tool_calls,
        started_at=metrics.started_at,
        completed_at=metrics.completed_at,
    )


async def _evaluation_run_response(run: Any) -> EvaluationRunResponse:
    metrics = await EvaluationRunService.get_attempt_metrics(run.id)
    activity = await EvaluationRunService.get_bulk_activity(run)
    prompt_uses = await get_system_prompt_uses(
        [
            item.conversation_id
            for question in run.questions
            for attempt in question.candidate_attempts
            for item in (attempt, *attempt.judge_attempts)
            if item.conversation_id is not None
        ]
    )
    return EvaluationRunResponse(
        id=run.id,
        name=run.name,
        is_skill_preview=(
            getattr(run, "agent_configuration", None) is not None
            and run.agent_configuration.get("skill_preview") is not None
        ),
        owner_user_id=run.owner_user_id,
        source_evaluation=getattr(run, "source_evaluation", None),
        trial_summary=(
            trial_summary(
                ProductRunReceipt.model_validate(run, from_attributes=True),
                EvaluationLabRunLink.model_validate(run.source_evaluation),
            )
            if getattr(run, "source_evaluation", None) and run.source_evaluation.get("trials_per_question", 1) > 1
            else None
        ),
        agent_configuration=(
            EvaluationAgentConfiguration.model_validate(run.agent_configuration).summary()
            if getattr(run, "agent_configuration", None) is not None
            else None
        ),
        status=run.status,
        created_at=run.created_at,
        updated_at=run.updated_at,
        question_set_ids=run.question_set_ids,
        max_cost_usd=run.max_cost_usd,
        judge=_evaluation_judge_response(run_judge(run)),
        activity=(
            EvaluationBulkActivityResponse(kind=activity.kind, enqueued=activity.enqueued, done=activity.done)
            if activity is not None
            else None
        ),
        questions=[
            EvaluationQuestionResponse(
                id=question.id,
                position=question.position,
                scenario_id=question.scenario_id,
                tool_mocks=question.tool_mocks,
                tool_effects_mode=question.tool_effects_mode,
                turns=question.turns,
                eval_environment=question.eval_environment,
                candidate_attempts=[
                    EvaluationCandidateAttemptResponse(
                        system_prompt_provenance=[
                            use
                            for use in prompt_uses.get(attempt.conversation_id, [])
                            if use.agent_id == attempt.agent_id
                        ],
                        id=attempt.id,
                        label=getattr(attempt, "label", None),
                        request_overrides_sha256=request_overrides_digest(attempt.request_overrides),
                        question_id=attempt.question_id,
                        agent_id=attempt.agent_id,
                        model_id=attempt.model_id,
                        reasoning=ReasoningConfig.model_validate(attempt.reasoning),
                        candidate_position=attempt.candidate_position,
                        attempt_number=attempt.attempt_number,
                        conversation_id=attempt.conversation_id,
                        candidate_answer=attempt.candidate_answer,
                        status=attempt.status,
                        error=attempt.error,
                        error_category=attempt.error_category,
                        failed_turn=attempt.failed_turn,
                        metrics=_evaluation_attempt_metrics_response(metrics[attempt.id]),
                        judge_attempts=[
                            EvaluationJudgeAttemptResponse(
                                system_prompt_provenance=[
                                    use
                                    for use in prompt_uses.get(judge_attempt.conversation_id, [])
                                    if use.agent_id == judge_attempt.judge_agent_id
                                ],
                                id=judge_attempt.id,
                                candidate_attempt_id=judge_attempt.candidate_attempt_id,
                                judge_agent_id=judge_attempt.judge_agent_id,
                                model_id=judge_attempt.model_id,
                                reasoning=ReasoningConfig.model_validate(judge_attempt.reasoning),
                                attempt_number=judge_attempt.attempt_number,
                                conversation_id=judge_attempt.conversation_id,
                                status=judge_attempt.status,
                                verdict=(
                                    EvaluationJudgeVerdict.model_validate(judge_attempt.verdict)
                                    if judge_attempt.verdict is not None
                                    else None
                                ),
                                turn_verdicts=judge_attempt.turn_verdicts,
                                judge_contract=judge_attempt.judge_contract,
                                error=judge_attempt.error,
                                error_category=judge_attempt.error_category,
                                metrics=_evaluation_attempt_metrics_response(metrics[judge_attempt.id]),
                            )
                            for judge_attempt in attempt.judge_attempts
                        ],
                    )
                    for attempt in question.candidate_attempts
                ],
            )
            for question in run.questions
        ],
    )


def _evaluation_run_list_item_response(
    run: EvaluationRunListItem,
) -> EvaluationRunListItemResponse:
    return EvaluationRunListItemResponse(
        id=run.id,
        name=run.name,
        owner_user_id=run.owner_user_id,
        status=run.status,
        created_at=run.created_at,
        updated_at=run.updated_at,
        question_set_ids=run.question_set_ids,
        max_cost_usd=run.max_cost_usd,
        judge=_evaluation_judge_response(run.judge),
        first_question=run.first_question,
        source_evaluation=(
            EvaluationLabRunLink.model_validate(run.source_evaluation) if run.source_evaluation is not None else None
        ),
        agent_ids=run.agent_ids,
        model_ids=run.model_ids,
        question_count=run.question_count,
        candidate_attempt_count=run.candidate_attempt_count,
        completed_candidate_attempt_count=run.completed_candidate_attempt_count,
        total_cost=_evaluation_report_metric_response(run.total_cost),
        total_execution_time=_evaluation_report_metric_response(run.total_execution_time),
    )


def _evaluation_judge_response(judge: EvaluationModelConfig) -> EvaluationJudgeResponse:
    return EvaluationJudgeResponse(model_id=judge.model_id, reasoning=judge.reasoning)


def _evaluation_report_metric_response(metric: EvaluationReportMetric) -> EvaluationReportMetricResponse:
    return EvaluationReportMetricResponse(
        value=metric.value,
        unit=metric.unit,
        status=metric.status,
        numerator=metric.numerator,
        denominator=metric.denominator,
        covered_attempts=metric.covered_attempts,
        total_attempts=metric.total_attempts,
        provenance=metric.provenance,
        reason=metric.reason,
    )


def _budget_limit_response(limit: AdmissionLimit) -> EvaluationBudgetLimitResponse:
    return EvaluationBudgetLimitResponse(
        cap_usd=limit.cap_usd,
        settled_usd=limit.settled_usd,
        held_usd=limit.held_usd,
        remaining_usd=limit.remaining_usd,
    )


def _evaluation_run_report_response(
    report: EvaluationRunReport, run_budget: EvaluationRunBudgetResponse | None
) -> EvaluationRunReportResponse:
    return EvaluationRunReportResponse(
        run_id=report.run_id,
        status=report.status,
        planned_attempts=report.planned_attempts,
        eligible_attempts=report.eligible_attempts,
        total_cost=_evaluation_report_metric_response(report.total_cost),
        max_cost_usd=report.max_cost_usd,
        judge=_evaluation_judge_response(report.judge),
        scoring_judges=[_evaluation_judge_response(judge) for judge in report.scoring_judges],
        run_budget=run_budget,
        total_execution_time=_evaluation_report_metric_response(report.total_execution_time),
        questions=[
            EvaluationQuestionReportResponse(
                question_id=question.question_id,
                position=question.position,
                total_cost=_evaluation_report_metric_response(question.total_cost),
                total_execution_time=_evaluation_report_metric_response(question.total_execution_time),
            )
            for question in report.questions
        ],
        candidates=[
            EvaluationCandidateReportResponse(
                candidate_position=candidate.candidate_position,
                agent_id=candidate.agent_id,
                model_id=candidate.model_id,
                reasoning=candidate.reasoning,
                planned_attempts=candidate.planned_attempts,
                eligible_attempts=candidate.eligible_attempts,
                scored_attempts=candidate.scored_attempts,
                passed_attempts=candidate.passed_attempts,
                failed_attempts=candidate.failed_attempts,
                planned_task_success=_evaluation_report_metric_response(candidate.planned_task_success),
                conditional_accuracy=_evaluation_report_metric_response(candidate.conditional_accuracy),
                scoring_coverage=_evaluation_report_metric_response(candidate.scoring_coverage),
                cost=_evaluation_report_metric_response(candidate.cost),
                latency=_evaluation_report_metric_response(candidate.latency),
                tokens=_evaluation_report_metric_response(candidate.tokens),
            )
            for candidate in report.candidates
        ],
    )


class EvaluationQuestionSetResponse(BaseModel):
    id: str
    name: str
    source: Literal["packaged", "user"]
    owner_user_id: str | None = Field(
        description="Canonical principal ID of the tenant member who created the set; null for packaged sets."
    )
    eval_environment: str | None
    mocked_tools: list[str] = Field(description="Exact tool names answered by eval_environment data.")
    live_tools: list[str] | None = Field(
        description=(
            "Unmocked tools and sub-agents eval_environment lets execute live; every other unmocked call is refused. "
            "Null when the set has no eval_environment or the environment declares no allowlist, in which case "
            "every unmocked tool executes live."
        )
    )
    created_at: datetime | None
    updated_at: datetime | None
    questions: list[EvaluationQuestionSetQuestionResponse]
    question_item_ids: list[str] | None = Field(
        description="Persisted item IDs in question order. Null for packaged sets."
    )
    excluded_scenario_count: int = Field(
        description="Source scenarios left out because a turn of theirs has no expected answer.",
    )


class EvaluationQuestionSetListResponse(BaseModel):
    question_sets: list[EvaluationQuestionSetResponse]
    total: int
    limit: int
    offset: int
    has_more: bool


class EvaluationQuestionSetPageResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    items: list[EvaluationQuestionSetResponse]
    next_cursor: str | None


class EvaluationConversationListResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    conversations: list[ConversationSummary]
    total: int
    limit: int
    offset: int
    has_more: bool


class EvaluationEnvironmentResponse(BaseModel):
    name: str
    mocked_tools: list[str] = Field(description="Exact tool names answered by this environment's fixture data.")
    live_tools: list[str] | None = Field(
        description="Unmocked tools allowed to execute live; null means every unmocked tool."
    )
    reference_datetime: datetime | None = Field(
        description="The fixed instant the environment's questions are asked at; null when they are asked now."
    )
    reference_timezone: str | None = Field(description="Fixed IANA business timezone; null when none is declared.")


class EvaluationEnvironmentListResponse(BaseModel):
    eval_environments: list[str]
    environments: list[EvaluationEnvironmentResponse] = Field(
        description="Every environment in eval_environments, in the same order, with its reference datetime."
    )


class EvaluationQuestionSetRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: StrictStr
    questions: list[EvaluationQuestionCreateRequest] = Field(..., min_length=1)
    eval_environment: StrictStr | None = None

    @field_validator("questions")
    @classmethod
    def validate_scenario_ids(
        cls, questions: list[EvaluationQuestionCreateRequest]
    ) -> list[EvaluationQuestionCreateRequest]:
        ids = [question.scenario_id for question in questions if question.scenario_id is not None]
        if len(set(ids)) != len(ids):
            raise ValueError("scenario_id must be unique within a question set")
        return questions

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        if not value or value != value.strip():
            raise ValueError("name must be a non-empty string without surrounding whitespace")
        if len(value) > 255:
            raise ValueError("name cannot exceed 255 characters")
        return value

    @field_validator("eval_environment")
    @classmethod
    def validate_eval_environment(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if eval_environment_registry.get(value) is None:
            raise ValueError(f"Unknown eval environment: {value}")
        return value


_QUESTION_SET_REVISION = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])?"
)


def _question_set_revision(value: object) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str) or not _QUESTION_SET_REVISION.fullmatch(value):
        raise ValueError("expected_updated_at must be an ISO datetime")
    try:
        parsed = datetime.fromisoformat(value)
        return parsed if parsed.tzinfo is None else parsed.astimezone(timezone.utc).replace(tzinfo=None)
    except (ValueError, OverflowError) as exc:
        raise ValueError("expected_updated_at must be a representable ISO datetime") from exc


class EvaluationQuestionSetReplaceRequest(EvaluationQuestionSetRequest):
    expected_updated_at: datetime | None = None

    _parse_revision = field_validator("expected_updated_at", mode="before")(_question_set_revision)


class EvaluationQuestionSetItemRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    expected_updated_at: datetime
    create: StrictBool
    question: EvaluationQuestionSetQuestionResponse
    source: DatasetQuestionSource | None = None

    _parse_revision = field_validator("expected_updated_at", mode="before")(_question_set_revision)


def _evaluation_question_set_response(
    question_set: EvaluationQuestionSet | PackagedEvaluationQuestionSet,
) -> EvaluationQuestionSetResponse:
    environment = cast(str | None, question_set.eval_environment)
    mocked_tools = []
    live_tools = None
    if environment is not None:
        if eval_environment_registry.get(environment) is None:
            live_tools = []
        else:
            mocked_tools = eval_environment_mocked_tools(environment)
            live_tools = eval_environment_live_tools(environment)
    if isinstance(question_set, PackagedEvaluationQuestionSet):
        return EvaluationQuestionSetResponse(
            id=question_set.id,
            name=question_set.name,
            source="packaged",
            owner_user_id=None,
            eval_environment=question_set.eval_environment,
            mocked_tools=mocked_tools,
            live_tools=live_tools,
            created_at=None,
            updated_at=None,
            question_item_ids=None,
            questions=[EvaluationQuestionSetQuestionResponse(**item.model_dump()) for item in question_set.questions],
            excluded_scenario_count=question_set.excluded_scenario_count,
        )
    mocked_tools = sorted(
        set(mocked_tools) | {mock["tool_name"] for item in question_set.questions for mock in item.tool_mocks}
    )
    return EvaluationQuestionSetResponse(
        id=question_set.id,
        name=question_set.name,
        source="user",
        owner_user_id=question_set.owner_user_id,
        eval_environment=question_set.eval_environment,
        mocked_tools=mocked_tools,
        live_tools=live_tools,
        created_at=question_set.created_at,
        updated_at=question_set.updated_at,
        question_item_ids=[item.id for item in question_set.questions],
        questions=[
            EvaluationQuestionSetQuestionResponse(
                turns=item.turns,
                scenario_id=item.scenario_id,
                eval_environment=item.eval_environment,
                tool_mocks=item.tool_mocks,
                tool_effects_mode=item.tool_effects_mode,
            )
            for item in question_set.questions
        ],
        excluded_scenario_count=0,
    )


def _question_set_input(request: EvaluationQuestionSetRequest) -> EvaluationQuestionSetInput:
    return EvaluationQuestionSetInput(
        name=request.name,
        questions=[EvaluationQuestionInput(**item.model_dump()) for item in request.questions],
        eval_environment=request.eval_environment,
    )


async def require_tenant_evaluation_run(
    run_id: str, current_user: AuthenticatedPrincipal, *, allow_skill_preview: bool = True
) -> EvaluationRun:
    """Return a run the caller may read and act on: view, report, rerun or cancel.

    Evaluations are shared by tenant: any user of the tenant sees and acts on every run, whoever launched it. The
    caller's tenant database is the only place the run is looked up, so another tenant's run is not found (404).
    """
    require_user_principal(current_user, detail="Evaluation runs require a user principal.")
    private_preview = await _require_private_preview_access(run_id, current_user)
    if private_preview and not allow_skill_preview:
        raise HTTPException(409, "Start or recover skill previews from their draft Save panel")
    run = await EvaluationRunService.get_run(run_id=run_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"Evaluation run '{run_id}' was not found")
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
        raise HTTPException(422, "Use the exact evaluation request key without surrounding whitespace")
    retained = await EvaluationRunService.get_request_receipt(caller=current_user, idempotency_key=idempotency_key)
    run_id = retained.run_id if retained is not None else None
    if retained is not None and run_id is None and not retained.cancel_requested:
        raise HTTPException(409, "The accepted evaluation was removed; its request key cannot be reused")
    if run_id is not None:
        await _require_private_preview_access(run_id, current_user)
    from framework.execution.runtime_scope_snapshot import RuntimeScopeSnapshot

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
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
) -> EvaluationRequestLookup:
    # Recheck current access before recording intent for an already accepted private run.
    await _evaluation_request_lookup(idempotency_key, current_user)
    run_id = await EvaluationRunService.cancel_request(caller=current_user, idempotency_key=idempotency_key)
    if run_id is not None:
        await _cancel_evaluation_run_for_user(run_id, current_user)
    return await _evaluation_request_lookup(idempotency_key, current_user)


async def _require_private_preview_access(run_id: str, principal: AuthenticatedPrincipal) -> bool:
    from framework.services.catalog_draft_service import CatalogDraftError
    from framework.services.skill_draft_preview_service import require_private_preview_access

    try:
        return await require_private_preview_access(run_id, principal.user_id)
    except (ConversationAccessDenied, CatalogDraftError) as exc:
        raise HTTPException(404, "Evaluation run was not found") from exc


@router.get("/runs/{run_id}/judge-calibration", response_model=RunJudgeCalibration)
async def show_judge_calibration(
    run_id: str, current_user: AuthenticatedPrincipal = Depends(get_current_principal)
) -> RunJudgeCalibration:
    require_user_principal(current_user, detail="Judge calibration requires a user principal.")
    await _require_private_preview_access(run_id, current_user)
    try:
        return await get_run_judge_calibration(run_id)
    except JudgeReviewNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.get("/runs/{run_id}/judge-reviews", response_model=RunJudgeReviews)
async def list_judge_reviews(
    run_id: str, current_user: AuthenticatedPrincipal = Depends(get_current_principal)
) -> RunJudgeReviews:
    require_user_principal(current_user, detail="Judge reviews require a user principal.")
    await _require_private_preview_access(run_id, current_user)
    try:
        return await get_run_judge_reviews(run_id)
    except JudgeReviewNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@router.put("/runs/{run_id}/judge-attempts/{attempt_id}/review", response_model=JudgeReview)
async def review_judge_attempt(
    run_id: str,
    attempt_id: str,
    body: JudgeReviewInput,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> JudgeReview:
    require_user_principal(current_user, detail="Judge reviews require a user principal.")
    await _require_private_preview_access(run_id, current_user)
    try:
        return await record_judge_review(run_id, attempt_id, current_user.user_id, body)
    except JudgeReviewNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except JudgeReviewConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


async def _require_question_set_editor(
    question_set_id: str, current_user: AuthenticatedPrincipal
) -> EvaluationQuestionSet:
    """Allow a question set's creator or a tenant admin to edit or delete it; every user may read it."""
    require_user_principal(current_user, detail="Evaluation question sets require a user principal.")
    question_set = await EvaluationRunService.get_question_set(question_set_id=question_set_id)
    if question_set is None:
        raise HTTPException(status_code=404, detail=f"Evaluation question set '{question_set_id}' was not found")
    if cast(str, question_set.owner_user_id) != current_user.user_id:
        detail = "Only a question set's creator or a tenant admin may change it."
        if not await is_tenant_admin_principal(current_user, detail=detail):
            raise HTTPException(status_code=403, detail=detail)
    return question_set


async def _validate_run_agent(agent_id: str) -> None:
    registry = get_agent_registry()
    result = await registry.get_agents_by_id([agent_id])
    if result.errors_by_id:
        raise HTTPException(
            status_code=503,
            detail="The agent catalog could not validate the requested evaluation agent.",
        )
    if result.agents_by_id.get(agent_id) is None:
        raise HTTPException(status_code=404, detail=f"Evaluation agent was not found: {agent_id}")


async def _evaluation_judge_config(
    requested: EvaluationJudgeCreateRequest | None, *, principal: AuthenticatedPrincipal
) -> tuple[str, EvaluationModelConfig]:
    """The judge agent and the judge a run uses: the requested one, else the agent's model and reasoning.

    A judge agent without a configured model resolves one through the tenant model waterfall.
    """
    judge = await get_agent_registry().get_agent_by_name(EVALUATION_JUDGE_AGENT_NAME)
    if judge is None:
        raise HTTPException(
            status_code=503,
            detail="The evaluation judge agent is not available.",
        )
    judge_agent_id = getattr(judge, "_db_agent_id", None)
    judge_config = getattr(judge, "config", None)
    judge_llm_config = getattr(judge_config, "llm_config", None)
    judge_model_id = judge_llm_config.get("model") if isinstance(judge_llm_config, dict) else None
    if not isinstance(judge_agent_id, str) or not judge_agent_id or judge_agent_id != judge_agent_id.strip():
        raise HTTPException(status_code=503, detail="The evaluation judge agent has invalid persisted identity.")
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
            raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not isinstance(judge_model_id, str) or not judge_model_id or judge_model_id != judge_model_id.strip():
        raise HTTPException(status_code=503, detail="The evaluation judge agent has an invalid configured model.")
    configured_reasoning = agent_turn_reasoning(
        judge_llm_config if isinstance(judge_llm_config, dict) else {}, judge_model_id
    )
    return judge_agent_id, EvaluationModelConfig(model_id=judge_model_id, reasoning=configured_reasoning)


async def _require_runnable_evaluation_models(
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
        raise HTTPException(
            status_code=422,
            detail={
                "message": "Evaluation models cannot run for this tenant: "
                + "; ".join(f"{item['model_id']}: {item['reason']}" for item in unavailable_candidates),
                "models": unavailable_candidates,
            },
        )
    for model_id in dict.fromkeys(judge_model_ids):
        if (reason := await unavailable_reason(model_id, judge=True)) is not None:
            raise HTTPException(
                status_code=422,
                detail=f"The evaluation judge model '{model_id}' cannot run for this tenant: {reason}",
            )


def require_recorded_model_in_catalog(model_id: str) -> None:
    """Reject reusing a recorded evaluation model that the current catalog no longer carries."""
    if is_supported_model(model_id):
        return
    reason = f"Model '{model_id}' is no longer in the model catalog."
    raise HTTPException(
        status_code=422,
        detail={
            "message": f"Evaluation models cannot run for this tenant: {model_id}: {reason}",
            "models": [{"model_id": model_id, "reason": reason}],
        },
    )


def _rejudge_config(run: Any, request: EvaluationRejudgeRequest) -> EvaluationModelConfig:
    """The judge a re-judge dispatches with: the request's override, else the run's judge."""
    if request.judge is None:
        return run_judge(run)
    return EvaluationModelConfig(model_id=request.judge.model_id, reasoning=request.judge.reasoning)


async def _require_runnable_candidate_reruns(
    tenant_id: str, run: Any, sources: list[Any], *, principal: AuthenticatedPrincipal
) -> None:
    """Check the models a rerun uses: each source candidate's and the run's judge."""
    await _require_runnable_evaluation_models(
        tenant_id,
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
    return EvaluationRunBudgetResponse(status="available", unavailable_reason=None, limit=_budget_limit_response(limit))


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
        "shared_budget": _budget_limit_response(headroom.funder),
        "user_budget": _budget_limit_response(headroom.user) if headroom.user is not None else None,
    }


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
        judge=_evaluation_judge_response(judge),
        projected_cost_usd=await EvaluationRunService.projected_bulk_cost(run, kind=kind, count=count),
        max_cost_usd=run.max_cost_usd,
        run_budget=await _run_budget_response(run, current_user.tenant_name),
        **await _monthly_budget_fields(current_user),
    )


def _require_bulk_action_headroom(preflight: EvaluationBulkActionPreflightResponse) -> None:
    """Refuse a bulk request whose limits cannot be read, or have nothing or less than its projected cost left."""
    unavailable = preflight.budget_unavailable_reason or (
        preflight.run_budget.unavailable_reason if preflight.run_budget is not None else None
    )
    if unavailable is not None:
        raise HTTPException(
            status_code=503,
            detail={
                "message": f"Evaluation budget headroom cannot be read: {unavailable}",
                "would_run": preflight.count,
            },
        )
    limits = {
        "run": preflight.run_budget.limit if preflight.run_budget is not None else None,
        "shared": preflight.shared_budget,
        "user": preflight.user_budget,
    }
    projected = preflight.projected_cost_usd
    exceeded = [
        {"budget": name, "cap_usd": str(limit.cap_usd), "remaining_usd": str(limit.remaining_usd)}
        for name, limit in limits.items()
        if limit is not None
        and (limit.remaining_usd <= 0 or (projected is not None and projected > limit.remaining_usd))
    ]
    if exceeded:
        raise HTTPException(
            status_code=422,
            detail={
                "message": f"{preflight.count} attempts would run"
                + (f" at a projected {projected} USD" if projected is not None else "")
                + ", more than these budgets have left: "
                + ", ".join(f"{item['budget']} ({item['remaining_usd']} USD left)" for item in exceeded),
                "would_run": preflight.count,
                "projected_cost_usd": str(projected) if projected is not None else None,
                "budgets": exceeded,
            },
        )


def _parse_judge_verdict(response: dict[str, Any], *, turn_count: int) -> _EvaluationJudgeReply:
    assistant_message = response.get("assistant_message")
    if not isinstance(assistant_message, str) or not assistant_message:
        raise _EvaluationChatFailure("Evaluation judge response is missing assistant_message", "invalid_judge_verdict")
    try:
        reply = _EvaluationJudgeReply.model_validate(json.loads(assistant_message))
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise _EvaluationChatFailure(
            "Evaluation judge response did not match the verdict schema", "invalid_judge_verdict"
        ) from exc
    if len(reply.turns) != turn_count:
        raise _EvaluationChatFailure(
            f"Evaluation judge response judged {len(reply.turns)} turns of a {turn_count}-turn question",
            "invalid_judge_verdict",
        )
    return reply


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
        response = await _existing_chat_response_payload(attempt.conversation_id, user_message.id)
        if not isinstance(response, dict):
            raise RuntimeError(f"Evaluation candidate response to turn {turn} was unavailable for judging.")
        _require_completed_evaluation_chat(response, role="candidate")
        answer = response.get("assistant_message")
        if not isinstance(answer, str) or not answer:
            raise RuntimeError(f"Evaluation candidate response to turn {turn} is unavailable for judging.")
        answers.append(answer)
    return answers


async def _await_evaluation_chat_response(response: Any) -> dict[str, Any]:
    """Wait for the terminal payload returned by automated ordinary chat."""
    if not isinstance(response, dict):
        raise RuntimeError("Evaluation chat response was not an object")
    if not response.get("in_progress"):
        return response

    conversation_id = response.get("conversation_id")
    message_id = response.get("message_id")
    if not isinstance(conversation_id, str) or not conversation_id:
        raise RuntimeError("Evaluation chat response is missing conversation_id")
    if not isinstance(message_id, str) or not message_id:
        raise RuntimeError("Evaluation chat response is missing message_id")

    while True:
        wake_cursor = await capture_conversation_stream_wake_cursor(conversation_id)
        terminal_response = await _existing_chat_response_payload(conversation_id, message_id)
        if terminal_response is None:
            raise RuntimeError("Evaluation chat response disappeared before completion")
        if isinstance(terminal_response, dict) and not terminal_response.get("in_progress"):
            return terminal_response
        with contextlib.suppress(asyncio.TimeoutError):
            await wait_for_conversation_stream_change(wake_cursor, timeout_seconds=0.25)


async def _cancel_evaluation_chat(conversation_id: str, *, tenant: str) -> bool:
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
    elif await _cancel_evaluation_chat(conversation_id, tenant=tenant):
        outcome = "and the chat was cancelled"
    else:
        outcome = "and cancelling the chat failed"
    return EvaluationTimeLimitExceeded(f"Evaluation {role} chat exceeded {limit} {outcome}.")


async def _execute_evaluation_run(
    *,
    run_id: str,
    current_user: AuthenticatedPrincipal,
    pending_items: list[PendingJobItem],
    ownership: BatchJobOwnership,
) -> None:
    candidate_attempt_ids: list[str] = []
    judge_attempt_ids: list[str] = []
    parsed_items: list[tuple[PendingJobItem, str, str]] = []
    for item in pending_items:
        if not isinstance(item.data, dict) or len(item.data) != 1:
            raise ValueError("Evaluation job contains an invalid work item")
        item_type, attempt_id = next(iter(item.data.items()))
        if (
            item_type not in {"candidate_attempt_id", "judge_attempt_id"}
            or not isinstance(attempt_id, str)
            or not attempt_id
        ):
            raise ValueError("Evaluation job contains an invalid work item")
        parsed_items.append((item, item_type, attempt_id))
        (candidate_attempt_ids if item_type == "candidate_attempt_id" else judge_attempt_ids).append(attempt_id)

    candidate_contexts, judge_contexts = await EvaluationRunService.get_work_item_contexts(
        run_id=run_id,
        candidate_attempt_ids=candidate_attempt_ids,
        judge_attempt_ids=judge_attempt_ids,
    )
    if set(candidate_attempt_ids) - candidate_contexts.keys() or set(judge_attempt_ids) - judge_contexts.keys():
        raise ValueError("Evaluation job references an attempt outside its run")

    judge_request_overrides = await EvaluationRunService.get_judge_request_overrides(run_id=run_id)
    lab_dispatch, saved_configuration = await EvaluationRunService.get_dispatch_configuration(run_id=run_id)
    from framework.services.skill_draft_preview_service import require_private_preview_access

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
        if not await EvaluationRunService.start_judge_attempt(
            run_id=run_id,
            ownership=ownership,
            judge_attempt_id=judge.id,
            judge_contract=capture_judge_contract(
                instructions=JUDGE_INSTRUCTIONS,
                role=EVALUATION_JUDGE_ROLE,
                response_format=cast(dict[str, Any], EVALUATION_JUDGE_RESPONSE_FORMAT),
            ),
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

    async def execute_judge(question: Any, attempt: Any, judge: Any, turn_answers: list[str]) -> None:
        if not await EvaluationRunService.start_judge_attempt(
            run_id=run_id,
            ownership=ownership,
            judge_attempt_id=judge.id,
            judge_contract=capture_judge_contract(
                instructions=JUDGE_INSTRUCTIONS,
                role=EVALUATION_JUDGE_ROLE,
                response_format=cast(dict[str, Any], EVALUATION_JUDGE_RESPONSE_FORMAT),
            ),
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
            async with (
                deadline,
                prepare_eval_attempt(scoring_request, judge_candidate_attempt_id=attempt.id) as scoring_resources,
            ):
                try:
                    if skill_preview is not None:
                        await require_private_preview_access(run_id, current_user.user_id)
                    raw_trace = await get_conversation_trace(attempt.conversation_id)
                    artifacts = await ArtifactService.get_artifacts_by_conversation(attempt.conversation_id)
                    try:
                        judge_trace = curated_judge_trace(
                            raw_trace, artifacts, [question_turn["question"] for question_turn in question.turns]
                        )
                        tool_failures = tool_requirement_failures(
                            [QuestionTurn.model_validate(turn) for turn in question.turns], judge_trace
                        )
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
                            max_chars=AGENT_REQUEST_MESSAGE_MAX_CHARS,
                        )
                    except ValueError as exc:
                        raise _EvaluationChatFailure(str(exc), "invalid_evaluation_input") from exc
                    judge_reasoning = ReasoningConfig.model_validate(judge.reasoning)
                    judge_request = BaseAgentRequest(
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
                            await _cancel_evaluation_chat(judge_conversation_id, tenant=current_user.tenant_name)
                    judge_response = await _await_evaluation_chat_response(submitted)
                    chat_running = False
                    _require_completed_evaluation_chat(judge_response, role="judge")
                finally:
                    if scoring_resources is not None and chat_running and judge_conversation_id is not None:
                        await _cancel_evaluation_chat(judge_conversation_id, tenant=current_user.tenant_name)
                        async with asyncio.timeout(30):
                            await _await_evaluation_chat_response(submitted)
            response_conversation_id = judge_response.get("conversation_id")
            if not isinstance(response_conversation_id, str) or not response_conversation_id:
                raise RuntimeError("Evaluation judge response is missing conversation_id")
            judge_conversation_id = response_conversation_id
            reply = _parse_judge_verdict(judge_response, turn_count=len(question.turns))
            turn_verdicts = [turn.model_dump() for turn in reply.turns]
            for number, reason in tool_failures.items():
                turn_verdicts[number - 1] = {
                    "turn": number,
                    "verdict": "fail",
                    "reason": (
                        f"Tool-use requirement failed: {reason} Judge assessment: {reply.turns[number - 1].reason}"
                    ),
                }
            outcome = EvaluationJudgeAttemptUpdate(
                judge_attempt_id=judge.id,
                status="completed",
                conversation_id=judge_conversation_id,
                verdict={
                    "verdict": "fail",
                    "reason": (
                        f"Tool-use requirement failed: {' '.join(tool_failures.values())} "
                        f"Judge assessment: {reply.reason}"
                    ),
                }
                if tool_failures
                else reply.model_dump(include={"verdict", "reason"}),
                turn_verdicts=turn_verdicts,
            )
        except BatchJobClaimLost:
            raise
        except Exception as exc:  # noqa: BLE001 - keep judge failures separate from candidate outcomes
            if isinstance(exc, TimeoutError) and deadline.expired():
                exc = await _expired_evaluation_chat("judge", judge_conversation_id, tenant=current_user.tenant_name)
            elif isinstance(exc, TimeoutError) and judge_conversation_id is not None:
                await _cancel_evaluation_chat(judge_conversation_id, tenant=current_user.tenant_name)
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

    async def execute_candidate(
        question: Any,
        attempt: Any,
        judge_attempts: list[Any],
    ) -> None:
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
                            if skill_preview is not None:
                                await require_private_preview_access(run_id, current_user.user_id)
                            if saved_configuration is not None or lab_dispatch is not None:
                                from framework.services.evaluation_config_integrity import (
                                    require_configuration_fingerprint,
                                )

                                try:
                                    await require_configuration_fingerprint(
                                        attempt.agent_id,
                                        current_user.user_id,
                                        saved_configuration["fingerprint"]
                                        if saved_configuration is not None
                                        else cast(dict, lab_dispatch).get("source_config_fingerprint"),
                                        snapshot=saved_configuration is not None,
                                    )
                                except ValueError as exc:
                                    raise _EvaluationChatFailure(str(exc), "validation_error") from exc
                            if turn > 1:
                                from framework.evals.attempt import verify_eval_attempt
                                from framework.extensions.eval_environments import EvalEnvironmentAttemptPhase

                                await verify_eval_attempt(EvalEnvironmentAttemptPhase.RESUME)
                            if turn > 1 and await EvaluationRunService.run_cancelled(run_id=run_id):
                                raise _EvaluationChatFailure(
                                    f"Run cancelled before turn {turn} was sent.", "request_cancelled"
                                )
                            deadline = asyncio.timeout(AGENTFLOW_EVALUATION_CHAT_TIMEOUT_SECONDS)
                            async with deadline:
                                # Every turn resolves the same conversation by its experiment origin.
                                candidate_request = BaseAgentRequest(
                                    **(attempt.request_overrides if attempt.request_overrides is not None else {}),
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
                                    title=f"Candidate · {attempt.model_id}",
                                )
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
                                                skill_preview=(
                                                    skill_preview.source
                                                    if skill_preview is not None and attempt.candidate_position == 1
                                                    else None
                                                ),
                                                private_draft_id=(
                                                    skill_preview.source.draft_id if skill_preview is not None else None
                                                ),
                                                private_draft_conversation_id=(
                                                    skill_preview.draft_conversation_id
                                                    if skill_preview is not None
                                                    else None
                                                ),
                                            ),
                                        ),
                                        armed=armed,
                                        attempt_id=attempt.id,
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
                                        await _cancel_evaluation_chat(conversation_id, tenant=current_user.tenant_name)
                                response = await _await_evaluation_chat_response(submitted)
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
                            turn_answers.append(answer)
                    finally:
                        if resources is not None and chat_running and conversation_id is not None:
                            await _cancel_evaluation_chat(conversation_id, tenant=current_user.tenant_name)
                            # Cancellation requests are best effort. Keep the staging lease until terminal readback.
                            async with asyncio.timeout(30):
                                await _await_evaluation_chat_response(submitted)
            except Exception as exc:  # noqa: BLE001 - isolate provider failures to this attempt
                if isinstance(exc, BatchJobClaimLost):
                    raise
                if isinstance(exc, TimeoutError) and deadline is not None and deadline.expired():
                    exc = await _expired_evaluation_chat("candidate", conversation_id, tenant=current_user.tenant_name)
                elif isinstance(exc, TimeoutError) and conversation_id is not None:
                    await _cancel_evaluation_chat(conversation_id, tenant=current_user.tenant_name)
                armed = [dispatch for turn_armed in armed_turns for dispatch in turn_armed]
                await EvaluationRunService.record_candidate_attempt(
                    run_id=run_id,
                    ownership=ownership,
                    outcome=EvaluationCandidateAttemptUpdate(
                        attempt_id=attempt.id,
                        status=await failure_status(exc, armed, chat_running=chat_running),
                        conversation_id=conversation_id,
                        error=redact_text(f"{type(exc).__name__}: {exc}", max_chars=500),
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
                for judge in judge_attempts:
                    if judge.status in {"pending", "running"}:
                        await record_judge_failure(judge, exc)
                return

        for judge in judge_attempts:
            if judge.status in {"pending", "running"}:
                await execute_judge(question, attempt, judge, turn_answers)

    async def execute_work_item(item_type: str, attempt_id: str) -> None:
        if item_type == "candidate_attempt_id":
            question, attempt, judges = candidate_contexts[attempt_id]
            await execute_candidate(question, attempt, judges)
            return
        question, attempt, judge = judge_contexts[attempt_id]
        if attempt.status != "completed" or not attempt.conversation_id:
            raise ValueError("Evaluation judge rerun requires its completed candidate attempt")
        try:
            turn_answers = await _candidate_turn_answers(attempt, turn_count=len(question.turns))
        except BatchJobClaimLost:
            raise
        except Exception as exc:  # noqa: BLE001 - keep candidate complete when judge input lookup fails
            await record_judge_failure(judge, exc)
            return
        await execute_judge(question, attempt, judge, turn_answers)

    workers = [
        asyncio.create_task(execute_work_item(item_type, attempt_id)) for _, item_type, attempt_id in parsed_items
    ]
    try:
        await asyncio.gather(*workers)
    except BaseException:
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        raise

    await save_results(
        ownership,
        [{"index": item.index, "success": True, "result": None, "error": None} for item, _, _ in parsed_items],
    )
    if skill_preview is not None:
        from framework.services.skill_draft_preview_service import publish_preview

        await publish_preview(run_id)


async def process_evaluation_run_job(
    *,
    job_id: str,
    request_payload: dict[str, Any],
    budget_context: dict[str, Any] | None,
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
            """Keep the concurrency limit's worth of work items in flight, claiming the next as each one finishes.

            Items are claimed in index order and each saves its own result, so a slow item never idles the other
            slots. Claiming stops once the job has no unclaimed items or the run is cancelled; the items in flight
            then finish, and ``True`` is returned when the run was cancelled.
            """
            in_flight: set[asyncio.Task[None]] = set()
            claimed_through: int | None = None
            claiming = True
            try:
                while claiming or in_flight:
                    open_slots = EVALUATION_CANDIDATE_CONCURRENCY_LIMIT - len(in_flight)
                    if claiming and open_slots:
                        if await EvaluationRunService.run_cancelled(run_id=run_id):
                            claiming = False
                        else:
                            pending_items = await get_pending_items(
                                job_id, limit=open_slots, after_index=claimed_through
                            )
                            if claimed_through is None and not pending_items:
                                raise ValueError("Evaluation job has no pending work items")
                            claiming = len(pending_items) == open_slots
                            for item in pending_items:
                                claimed_through = item.index
                                in_flight.add(
                                    asyncio.create_task(
                                        _execute_evaluation_run(
                                            run_id=run_id,
                                            current_user=principal,
                                            pending_items=[item],
                                            ownership=ownership,
                                        )
                                    )
                                )
                    if in_flight:
                        done, in_flight = await asyncio.wait(in_flight, return_when=asyncio.FIRST_COMPLETED)
                        for task in done:
                            task.result()
            except BaseException:
                for task in in_flight:
                    task.cancel()
                await asyncio.gather(*in_flight, return_exceptions=True)
                raise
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
            from framework.services.skill_draft_preview_service import publish_preview

            await publish_preview(run_id)
        else:
            await mark_failed(ownership, error)
        raise
    finally:
        clear_context()


@router.post("/question-sets", response_model=EvaluationQuestionSetResponse, status_code=201)
async def create_evaluation_question_set(
    request: EvaluationQuestionSetRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationQuestionSetResponse:
    require_user_principal(current_user, detail="Evaluation question sets require a user principal.")
    await validate_question_tool_mocks(request.questions)
    question_set_id = await EvaluationRunService.create_question_set(
        owner_user_id=current_user.user_id, question_set=_question_set_input(request)
    )
    question_set = await EvaluationRunService.get_question_set(question_set_id=question_set_id)
    if question_set is None:
        raise RuntimeError(f"Evaluation question set '{question_set_id}' disappeared after creation")
    return _evaluation_question_set_response(question_set)


@router.get("/question-sets", response_model=EvaluationQuestionSetListResponse)
async def list_evaluation_question_sets(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationQuestionSetListResponse:
    require_user_principal(current_user, detail="Evaluation question sets require a user principal.")
    packaged_count = packaged_question_set_count()
    packaged_offset = min(offset, packaged_count)
    packaged_question_sets = packaged_question_set_page(
        offset=packaged_offset,
        limit=min(limit, packaged_count - packaged_offset),
    )
    user_question_sets, user_total = await EvaluationRunService.list_question_sets(
        limit=max(1, limit - len(packaged_question_sets)),
        offset=max(0, offset - packaged_count),
    )
    question_sets = [
        *packaged_question_sets,
        *user_question_sets[: max(0, limit - len(packaged_question_sets))],
    ]
    total = packaged_count + user_total
    return EvaluationQuestionSetListResponse(
        question_sets=[_evaluation_question_set_response(question_set) for question_set in question_sets],
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + limit < total,
    )


@router.get("/environments", response_model=EvaluationEnvironmentListResponse)
async def list_evaluation_environments(
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationEnvironmentListResponse:
    require_user_principal(current_user, detail="Evaluation environments require a user principal.")
    names = list(eval_environment_registry.names())
    return EvaluationEnvironmentListResponse(
        eval_environments=names,
        environments=[
            EvaluationEnvironmentResponse(
                name=name,
                reference_datetime=eval_environment_reference_datetime(name),
                reference_timezone=eval_environment_timezone(name),
                mocked_tools=eval_environment_mocked_tools(name),
                live_tools=eval_environment_live_tools(name),
            )
            for name in names
        ],
    )


@router.get("/question-sets/page", response_model=EvaluationQuestionSetPageResponse)
async def page_saved_evaluation_question_sets(
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=4096)] = None,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationQuestionSetPageResponse:
    """Page saved sets in immutable creation order, independently of packaged read-only content."""
    require_user_principal(current_user, detail="Evaluation question sets require a user principal.")
    context = _evaluation_page_context(current_user, "saved-evaluation-question-sets")
    try:
        after = decode_timestamp_cursor(cursor, context=context, field="created_at") if cursor is not None else None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    items = await EvaluationRunService.page_question_sets(limit=limit + 1, after=after)
    next_cursor = None
    if len(items) > limit:
        anchor = items[limit - 1]
        next_cursor = encode_timestamp_cursor(
            cast(datetime, anchor.created_at), cast(str, anchor.id), context=context, field="created_at"
        )
    return EvaluationQuestionSetPageResponse(
        items=[_evaluation_question_set_response(item) for item in items[:limit]], next_cursor=next_cursor
    )


@router.get("/question-sets/{question_set_id}", response_model=EvaluationQuestionSetResponse)
async def get_evaluation_question_set(
    question_set_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationQuestionSetResponse:
    require_user_principal(current_user, detail="Evaluation question sets require a user principal.")
    packaged_question_set = find_packaged_question_set(question_set_id)
    if packaged_question_set is not None:
        return _evaluation_question_set_response(packaged_question_set)
    question_set = await EvaluationRunService.get_question_set(question_set_id=question_set_id)
    if question_set is None:
        raise HTTPException(status_code=404, detail=f"Evaluation question set '{question_set_id}' was not found")
    return _evaluation_question_set_response(question_set)


@router.put("/question-sets/{question_set_id}", response_model=EvaluationQuestionSetResponse)
async def replace_evaluation_question_set(
    request: EvaluationQuestionSetReplaceRequest,
    question_set_id: Annotated[str, Path(min_length=1, max_length=255)],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
) -> EvaluationQuestionSetResponse:
    await _require_question_set_editor(question_set_id, current_user)
    await validate_question_tool_mocks(request.questions)
    try:
        replaced = await EvaluationRunService.replace_question_set(
            question_set_id=question_set_id,
            question_set=_question_set_input(request),
            expected_updated_at=request.expected_updated_at,
        )
    except EvaluationQuestionSetConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if replaced is None:
        raise HTTPException(status_code=404, detail=f"Evaluation question set '{question_set_id}' was not found")
    return _evaluation_question_set_response(replaced)


@router.put("/question-sets/{question_set_id}/questions/{item_id}", response_model=EvaluationQuestionSetResponse)
async def save_evaluation_question_set_item(
    request: EvaluationQuestionSetItemRequest,
    question_set_id: Annotated[str, Path(min_length=1, max_length=255)],
    item_id: Annotated[str, Path(pattern=r"^question_set_item_(?:[0-9a-f]{24}|[0-9a-f]{32})$")],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_principal)],
) -> EvaluationQuestionSetResponse:
    current = await _require_question_set_editor(question_set_id, current_user)
    if request.source is not None:
        await require_tenant_admin_principal(
            current_user, detail="Tenant admin permission required to copy evaluation questions"
        )
    if cast(datetime, current.updated_at) != request.expected_updated_at:
        raise HTTPException(status_code=409, detail="The question set changed. Reload it before saving.")
    saved = next((item for item in current.questions if item.id == item_id), None)
    if (saved is None) != request.create:
        raise HTTPException(status_code=409, detail="The question is no longer at the expected saved version.")
    environment = request.question.eval_environment
    if (
        environment is not None
        and (saved is None or environment != saved.eval_environment)
        and eval_environment_registry.get(environment) is None
    ):
        raise HTTPException(status_code=422, detail="Choose a registered evaluation environment.")
    if saved is None or saved.tool_mocks != [mock.model_dump(mode="json") for mock in request.question.tool_mocks]:
        await validate_question_tool_mocks([request.question])
    try:
        result = await EvaluationRunService.save_question_set_item(
            question_set_id=question_set_id,
            item_id=item_id,
            question=request.question,
            expected_updated_at=request.expected_updated_at,
            create=request.create,
            **(
                {"source": request.source, "source_user_id": current_user.user_id} if request.source is not None else {}
            ),
        )
    except ConversationAccessDenied as exc:
        raise HTTPException(status_code=404, detail="Source conversation not found") from exc
    except DatasetSourceChanged as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except EvaluationQuestionSetConflictError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=404, detail=f"Evaluation question set '{question_set_id}' was not found")
    return _evaluation_question_set_response(result)


@router.delete("/question-sets/{question_set_id}", status_code=204)
async def delete_evaluation_question_set(
    question_set_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> Response:
    await _require_question_set_editor(question_set_id, current_user)
    deleted = await EvaluationRunService.delete_question_set(question_set_id=question_set_id)
    if not deleted:
        raise HTTPException(status_code=404, detail=f"Evaluation question set '{question_set_id}' was not found")
    return Response(status_code=204)


async def _run_again_questions(request: EvaluationRunCreateRequest) -> list[EvaluationQuestionInput] | None:
    if request.source_run_id is None:
        return None
    source = await EvaluationRunService.get_run(run_id=request.source_run_id)
    if source is None:
        raise HTTPException(404, "Original evaluation run was not found")
    if source.agent_configuration is not None and source.agent_configuration.get("skill_preview") is not None:
        raise HTTPException(409, "Start or recover skill previews from their draft Save panel")
    if request.use_current_question_sets:
        return None
    if request.question_set_ids != source.question_set_ids:
        raise HTTPException(422, "Choose the original question sets or omit source_run_id to use different sets")
    try:
        return [
            EvaluationQuestionInput(
                turns=q.turns,
                scenario_id=q.scenario_id,
                eval_environment=q.eval_environment,
                tool_mocks=q.tool_mocks,
                tool_effects_mode=q.tool_effects_mode,
            )
            for q in source.questions
        ]
    except ValidationError as exc:
        raise HTTPException(
            409, "Historical questions do not meet the current evaluation contract; create a new question set."
        ) from exc


async def _run_again_configurations(
    request: EvaluationRunCreateRequest,
) -> tuple[list[EvaluationModelConfig], dict[str, Any] | None, dict[str, Any] | None, dict[str, Any] | None]:
    source = await EvaluationRunService.get_run(run_id=request.source_run_id) if request.source_run_id else None
    if request.source_run_id and source is None:
        raise HTTPException(404, "Original evaluation run was not found")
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
            raise HTTPException(422, "The source configuration must belong to this run and agent")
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
                raise HTTPException(422, f"Inherited settings cannot run with {candidate.model_id}: {exc}") from exc
        configurations.append(
            EvaluationModelConfig(
                model_id=candidate.model_id,
                reasoning=candidate.reasoning,
                request_overrides=original.request_overrides if original is not None else None,
                label=original.label if original is not None else None,
            )
        )
        if source_link is not None:
            if candidate.source_candidate_position is None or candidate.source_candidate_position >= len(
                source_link.candidate_ids
            ):
                raise HTTPException(422, "Select the source draft configuration for every model comparison")
            linked_candidates.append(source_link.candidate_ids[candidate.source_candidate_position])
    judge_overrides = await EvaluationRunService.get_judge_request_overrides(run_id=source.id) if source else None
    lineage = None
    if source_link is not None:
        if request.use_current_question_sets or request.question_set_ids != source.question_set_ids:
            raise HTTPException(422, "Keep the tested question snapshots when comparing Lab models")
        lineage = source_link.model_copy(
            update={"candidate_ids": linked_candidates, "baseline_candidate_position": None}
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


@router.post("/runs", response_model=EvaluationRunResponse, status_code=202)
async def create_evaluation_run(
    request: EvaluationRunCreateRequest,
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationRunResponse:
    """Queue every question against the selected agent with each model override."""
    require_user_principal(current_user, detail="Evaluation runs require a user principal.")
    if idempotency_key != idempotency_key.strip():
        raise HTTPException(status_code=400, detail="Idempotency-Key must not include surrounding whitespace")
    current_user = await get_execution_principal(http_request, current_user)
    await _validate_run_agent(request.agent_id)
    snapshot_questions = await _run_again_questions(request)
    configurations, judge_overrides, lineage, saved_configuration = await _run_again_configurations(request)
    judge_agent_id, judge = await _evaluation_judge_config(request.judge, principal=current_user)
    await _require_runnable_evaluation_models(
        current_user.tenant_name,
        principal=current_user,
        candidate_model_ids=[candidate.model_id for candidate in request.candidates],
        judge_model_ids=[judge.model_id],
    )
    try:
        run_id = await EvaluationRunService.create_run(
            name=request.name,
            question_set_ids=request.question_set_ids,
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
            execution_principal=current_user,
            idempotency_key=idempotency_key,
        )
    except EvaluationQuestionSetNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail=f"Evaluation question set '{exc.args[0]}' was not found",
        ) from exc
    except EvalEnvironmentError as exc:
        raise HTTPException(
            status_code=409, detail={"code": "eval_environment_unavailable", "message": str(exc)}
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    run = await EvaluationRunService.get_run(run_id=run_id)
    if run is None:
        raise RuntimeError(f"Evaluation run '{run_id}' disappeared after queueing")
    return await _evaluation_run_response(run)


@router.post("/runs/preflight", response_model=EvaluationRunPreflightResponse)
async def preflight_evaluation_run(
    request: EvaluationRunCreateRequest,
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationRunPreflightResponse:
    """Show the planned slots and enforced budget headroom before anything is queued."""
    require_user_principal(current_user, detail="Evaluation runs require a user principal.")
    current_user = await get_execution_principal(http_request, current_user)
    _judge_agent_id, judge = await _evaluation_judge_config(request.judge, principal=current_user)
    await _require_runnable_evaluation_models(
        current_user.tenant_name,
        principal=current_user,
        candidate_model_ids=[],
        judge_model_ids=[judge.model_id],
    )
    try:
        snapshot_questions = await _run_again_questions(request)
        _, _, lineage, saved_configuration = await _run_again_configurations(request)
        expected = (
            saved_configuration["fingerprint"]
            if saved_configuration is not None
            else (lineage.get("source_config_fingerprint") if lineage is not None else None)
        )
        if expected is not None:
            from framework.services.evaluation_config_integrity import require_configuration_fingerprint

            await require_configuration_fingerprint(
                request.agent_id, current_user.user_id, expected, snapshot=saved_configuration is not None
            )
        question_count = (
            len(snapshot_questions)
            if snapshot_questions is not None
            else await EvaluationRunService.count_questions(question_set_ids=request.question_set_ids)
        )
    except EvaluationQuestionSetNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail=f"Evaluation question set '{exc.args[0]}' was not found",
        ) from exc
    except EvalEnvironmentError as exc:
        raise HTTPException(
            status_code=409, detail={"code": "eval_environment_unavailable", "message": str(exc)}
        ) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    slots = question_count * len(request.candidates)
    return EvaluationRunPreflightResponse(
        candidate_slots=slots,
        judge_slots=slots,
        judge=_evaluation_judge_response(judge),
        max_cost_usd=Decimal(request.max_cost_usd) if request.max_cost_usd is not None else None,
        **await _monthly_budget_fields(current_user),
    )


@router.get("/runs", response_model=EvaluationRunListResponse)
async def list_evaluation_runs(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationRunListResponse:
    require_user_principal(current_user, detail="Evaluation runs require a user principal.")
    runs, total = await EvaluationRunService.list_runs(limit=limit, offset=offset)
    return EvaluationRunListResponse(
        runs=[_evaluation_run_list_item_response(run) for run in runs],
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + limit < total,
    )


def _evaluation_page_context(principal: AuthenticatedPrincipal, listing: str) -> str:
    return hashlib.sha256(
        json.dumps(
            [principal.tenant_name, principal.user_id, current_runtime_scope_partition(), listing],
            separators=(",", ":"),
        ).encode()
    ).hexdigest()


@router.get("/runs/page", response_model=EvaluationRunPageResponse)
async def page_evaluation_runs(
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    cursor: Annotated[str | None, Query(min_length=1, max_length=4096)] = None,
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationRunPageResponse:
    """Continue immutable creation order; new runs are picked up by refreshing page one."""
    require_user_principal(current_user, detail="Evaluation runs require a user principal.")
    context = _evaluation_page_context(current_user, "evaluation-runs")
    try:
        after = decode_timestamp_cursor(cursor, context=context, field="created_at") if cursor is not None else None
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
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
    return await _evaluation_run_response(await require_tenant_evaluation_run(run_id, current_user))


@router.post("/runs/{run_id}/cancel", response_model=EvaluationRunResponse)
async def cancel_evaluation_run(
    run_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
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
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    await asyncio.gather(
        *(
            _cancel_evaluation_chat(conversation_id, tenant=current_user.tenant_name)
            for conversation_id in conversation_ids
        )
    )
    from framework.services.skill_draft_preview_service import publish_preview

    await publish_preview(run_id)
    return await _evaluation_run_response(await require_tenant_evaluation_run(run_id, current_user))


@router.post("/runs/{run_id}/rerun-failed/preflight", response_model=EvaluationBulkActionPreflightResponse)
async def preflight_evaluation_rerun_failed(
    request: EvaluationRerunFailedRequest,
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    run_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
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
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationBulkActionResponse:
    """Queue a new attempt and judge for every current execution failure or answer judged wrong.

    Only the latest candidate and its latest judge determine quality failures; that judge must be completed.
    Unknown candidate outcomes are included unless ``include_unknown`` is false.

    The caller funds the new attempts. Refused with 409 while the run is processing a job (another rerun, bulk or
    single) or once it is cancelled, and with 422 when a budget the attempts are admitted against has nothing left.
    """
    run = await require_tenant_evaluation_run(run_id, current_user, allow_skill_preview=False)
    if idempotency_key != idempotency_key.strip():
        raise HTTPException(status_code=400, detail="Idempotency-Key must not include surrounding whitespace")
    current_user = await get_execution_principal(http_request, current_user)

    async def admit(sources: list[Any]) -> None:
        await _require_runnable_candidate_reruns(current_user.tenant_name, run, sources, principal=current_user)
        _require_bulk_action_headroom(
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
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return EvaluationBulkActionResponse(
        run_id=run_id, kind="rerun_failed", count=len(attempt_ids), attempt_ids=attempt_ids
    )


@router.post("/runs/{run_id}/rejudge/preflight", response_model=EvaluationBulkActionPreflightResponse)
async def preflight_evaluation_rejudge(
    request: EvaluationRejudgeRequest,
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    run_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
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
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationBulkActionResponse:
    """Queue, as one job, a new judge attempt for every completed latest attempt, or only those with a verdict.

    ``judge`` overrides the run's judge for these judge attempts only; each records the judge it dispatches with.
    The caller funds them. Refused like rerun-failed.
    """
    run = await require_tenant_evaluation_run(run_id, current_user, allow_skill_preview=False)
    if idempotency_key != idempotency_key.strip():
        raise HTTPException(status_code=400, detail="Idempotency-Key must not include surrounding whitespace")
    current_user = await get_execution_principal(http_request, current_user)
    judge = _rejudge_config(run, request)

    async def admit(targets: list[Any]) -> None:
        await _require_runnable_evaluation_models(
            current_user.tenant_name,
            principal=current_user,
            candidate_model_ids=[],
            judge_model_ids=[judge.model_id],
        )
        _require_bulk_action_headroom(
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
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return EvaluationBulkActionResponse(
        run_id=run_id, kind="rejudge", count=len(judge_attempt_ids), attempt_ids=judge_attempt_ids
    )


@router.post(
    "/runs/{run_id}/candidate-attempts/{attempt_id}/rerun", response_model=EvaluationRunResponse, status_code=202
)
async def rerun_evaluation_candidate_attempt(
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128),
    run_id: str = Path(..., min_length=1),
    attempt_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationRunResponse:
    run = await require_tenant_evaluation_run(run_id, current_user, allow_skill_preview=False)
    if idempotency_key != idempotency_key.strip():
        raise HTTPException(status_code=400, detail="Idempotency-Key must not include surrounding whitespace")
    current_user = await get_execution_principal(http_request, current_user)
    source = next(
        (attempt for question in run.questions for attempt in question.candidate_attempts if attempt.id == attempt_id),
        None,
    )
    if source is None:
        raise HTTPException(status_code=404, detail=f"Evaluation candidate attempt '{attempt_id}' was not found")
    await _require_runnable_candidate_reruns(current_user.tenant_name, run, [source], principal=current_user)
    try:
        await EvaluationRunService.rerun_candidate_attempt(
            run_id=run_id,
            source_attempt_id=attempt_id,
            execution_principal=current_user,
            idempotency_key=idempotency_key,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return await _evaluation_run_response(await require_tenant_evaluation_run(run_id, current_user))


@router.post("/runs/{run_id}/questions/{question_id}/rerun", response_model=EvaluationRunResponse, status_code=202)
async def rerun_evaluation_question(
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128),
    run_id: str = Path(..., min_length=1),
    question_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationRunResponse:
    run = await require_tenant_evaluation_run(run_id, current_user, allow_skill_preview=False)
    if idempotency_key != idempotency_key.strip():
        raise HTTPException(status_code=400, detail="Idempotency-Key must not include surrounding whitespace")
    current_user = await get_execution_principal(http_request, current_user)
    question = next((item for item in run.questions if item.id == question_id), None)
    if question is None:
        raise HTTPException(status_code=404, detail=f"Evaluation question '{question_id}' was not found")
    await _require_runnable_candidate_reruns(
        current_user.tenant_name,
        run,
        [attempt for attempt in question.candidate_attempts if attempt.attempt_number == 1],
        principal=current_user,
    )
    try:
        await EvaluationRunService.rerun_question(
            run_id=run_id,
            question_id=question_id,
            execution_principal=current_user,
            idempotency_key=idempotency_key,
        )
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return await _evaluation_run_response(await require_tenant_evaluation_run(run_id, current_user))


@router.post(
    "/runs/{run_id}/judge-attempts/{judge_attempt_id}/rerun", response_model=EvaluationRunResponse, status_code=202
)
async def rerun_evaluation_judge_attempt(
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    idempotency_key: str = Header(..., alias="Idempotency-Key", min_length=1, max_length=128),
    run_id: str = Path(..., min_length=1),
    judge_attempt_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationRunResponse:
    run = await require_tenant_evaluation_run(run_id, current_user, allow_skill_preview=False)
    if idempotency_key != idempotency_key.strip():
        raise HTTPException(status_code=400, detail="Idempotency-Key must not include surrounding whitespace")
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
        raise HTTPException(status_code=404, detail=f"Evaluation judge attempt '{judge_attempt_id}' was not found")
    await _require_runnable_evaluation_models(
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
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return await _evaluation_run_response(await require_tenant_evaluation_run(run_id, current_user))


@router.get("/runs/{run_id}/report", response_model=EvaluationRunReportResponse)
async def get_evaluation_run_report(
    run_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationRunReportResponse:
    run = await require_tenant_evaluation_run(run_id, current_user)
    report = (await EvaluationRunService.get_reports([run]))[run.id]
    return _evaluation_run_report_response(report, await _run_budget_response(run, current_user.tenant_name))


@router.post("/{agent_id}/chat")
async def chat_with_agent_for_eval(
    request: BaseAgentRequest,
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    agent_id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> Any:
    """Run one user-authorized evaluation turn through the ordinary chat executor."""
    require_user_principal(
        current_user,
        detail="Evaluation chat requires a user principal.",
    )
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


@router.get("", response_model=EvaluationConversationListResponse)
async def list_evaluation_conversations(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationConversationListResponse:
    """List the tenant's evaluation conversations; every tenant user reads all of them."""
    require_user_principal(
        current_user,
        detail="Evaluation conversations require a user principal.",
    )

    conversations, total = await asyncio.gather(
        ConversationService.list_conversations(
            user_id=current_user.user_id,
            viewer_user_id=current_user.user_id,
            owner_user_id=EVALUATION_SERVICE_IDENTITY.user_id,
            origin_type=EXPERIMENT_ORIGIN_TYPE,
            limit=limit,
            offset=offset,
        ),
        ConversationService.count_conversations(
            user_id=current_user.user_id,
            viewer_user_id=current_user.user_id,
            owner_user_id=EVALUATION_SERVICE_IDENTITY.user_id,
            origin_type=EXPERIMENT_ORIGIN_TYPE,
        ),
    )

    return EvaluationConversationListResponse(
        conversations=[ConversationSummary(**_conversation_summary_payload(item)) for item in conversations],
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + limit < total,
    )
