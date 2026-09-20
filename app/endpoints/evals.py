"""Authenticated evaluation entry points over the existing chat path."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Literal
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException, Path, Query
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, ConfigDict, Field, StrictStr, field_validator, model_validator
from starlette.requests import Request as StarletteRequest

from app.endpoints.conversations import ConversationListResponse, ConversationSummary, _conversation_summary_payload
from app.endpoints.execution import _chat_with_agent_impl
from app.endpoints.execution_principal import get_execution_principal
from app.endpoints.principal_guards import require_user_principal
from app.endpoints.shared import MESSAGE_MAX_CHARS, BaseAgentRequest, get_agent_registry
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_principal, security
from app.middleware.tracing_middleware import REQUEST_RECEIVED_AT_SCOPE_KEY
from config.settings import EVALUATION_CANDIDATE_CONCURRENCY_LIMIT
from framework.database.base import EXPERIMENT_ORIGIN_TYPE
from framework.llm.model_registry import SupportedModelId
from framework.security.redaction import redact_text
from framework.services.conversation_service import ConversationService
from framework.services.evaluation_run_service import (
    EvaluationCandidateAttemptUpdate,
    EvaluationQuestionInput,
    EvaluationRunService,
)

router = APIRouter(prefix="/evals", tags=["Evaluations"])

EvaluationRunStatus = Literal["running", "completed", "failed"]
EvaluationCandidateAttemptStatus = Literal["pending", "running", "completed", "failed"]


class EvaluationQuestionCreateRequest(BaseModel):
    """One evaluation prompt and the answer it should be judged against."""

    model_config = ConfigDict(extra="forbid")

    question: StrictStr
    expected_answer: StrictStr

    @field_validator("question", "expected_answer")
    @classmethod
    def validate_text(cls, value: str) -> str:
        if not value or value != value.strip():
            raise ValueError("question and expected_answer must be non-empty strings without surrounding whitespace")
        if len(value) > MESSAGE_MAX_CHARS:
            raise ValueError(f"question and expected_answer cannot exceed {MESSAGE_MAX_CHARS} characters")
        return value


class EvaluationRunCreateRequest(BaseModel):
    """Questions evaluated by one agent with one or more model candidates."""

    model_config = ConfigDict(extra="forbid")

    questions: list[EvaluationQuestionCreateRequest] = Field(..., min_length=1, max_length=10)
    agent_id: StrictStr
    model_ids: list[SupportedModelId] = Field(..., min_length=1, max_length=10)

    @field_validator("agent_id")
    @classmethod
    def validate_agent_id(cls, value: str) -> str:
        if not value or value != value.strip():
            raise ValueError("agent_id must be a non-empty string without surrounding whitespace")
        return value

    @field_validator("model_ids")
    @classmethod
    def validate_model_ids(cls, value: list[str]) -> list[str]:
        if len(set(value)) != len(value):
            raise ValueError("model_ids must not contain duplicates")
        return value

    @model_validator(mode="after")
    def validate_matrix_size(self) -> EvaluationRunCreateRequest:
        if len(self.questions) * len(self.model_ids) > 20:
            raise ValueError("an evaluation run cannot contain more than 20 candidate attempts")
        return self


class EvaluationCandidateAttemptResponse(BaseModel):
    id: str
    question_id: str
    agent_id: str
    model_id: str | None
    candidate_position: int
    attempt_number: int
    conversation_id: str | None
    status: EvaluationCandidateAttemptStatus
    error: str | None


class EvaluationQuestionResponse(BaseModel):
    id: str
    position: int
    question: str
    expected_answer: str | None
    candidate_attempts: list[EvaluationCandidateAttemptResponse]


class EvaluationRunResponse(BaseModel):
    id: str
    status: EvaluationRunStatus
    created_at: datetime
    updated_at: datetime
    questions: list[EvaluationQuestionResponse]


class EvaluationRunListResponse(BaseModel):
    runs: list[EvaluationRunResponse]
    total: int
    limit: int
    offset: int
    has_more: bool


def _evaluation_run_response(run: Any) -> EvaluationRunResponse:
    return EvaluationRunResponse(
        id=run.id,
        status=run.status,
        created_at=run.created_at,
        updated_at=run.updated_at,
        questions=[
            EvaluationQuestionResponse(
                id=question.id,
                position=question.position,
                question=question.question,
                expected_answer=question.expected_answer,
                candidate_attempts=[
                    EvaluationCandidateAttemptResponse(
                        id=attempt.id,
                        question_id=attempt.question_id,
                        agent_id=attempt.agent_id,
                        model_id=attempt.model_id,
                        candidate_position=attempt.candidate_position,
                        attempt_number=attempt.attempt_number,
                        conversation_id=attempt.conversation_id,
                        status=attempt.status,
                        error=attempt.error,
                    )
                    for attempt in question.candidate_attempts
                ],
            )
            for question in run.questions
        ],
    )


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


async def _execute_evaluation_run(
    *,
    run_id: str,
    owner_user_id: str,
    current_user: AuthenticatedPrincipal,
    credentials: HTTPAuthorizationCredentials | None,
) -> None:
    run = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=owner_user_id)
    if run is None:
        raise RuntimeError(f"Evaluation run '{run_id}' was not created")

    candidate_concurrency = asyncio.Semaphore(EVALUATION_CANDIDATE_CONCURRENCY_LIMIT)

    async def execute_attempt(question: Any, attempt: Any) -> EvaluationCandidateAttemptUpdate:
        async with candidate_concurrency:
            try:
                response = await _chat_with_agent_impl(
                    request=BaseAgentRequest(
                        message=question.question,
                        message_id=f"message_{attempt.id}",
                        stream=False,
                        automated=False,
                        model=attempt.model_id,
                    ),
                    id=attempt.agent_id,
                    current_user=current_user,
                    credentials=credentials,
                    experiment_id=attempt.id,
                )
                conversation_id = response.get("conversation_id") if isinstance(response, dict) else None
                if not isinstance(conversation_id, str) or not conversation_id:
                    raise RuntimeError("Evaluation attempt response is missing conversation_id")
                return EvaluationCandidateAttemptUpdate(
                    attempt_id=attempt.id,
                    status="completed",
                    conversation_id=conversation_id,
                )
            except Exception as exc:  # noqa: BLE001 - one failed candidate must not hide other attempts
                return EvaluationCandidateAttemptUpdate(
                    attempt_id=attempt.id,
                    status="failed",
                    error=redact_text(f"{type(exc).__name__}: {exc}", max_chars=500),
                )

    attempts = [(question, attempt) for question in run.questions for attempt in question.candidate_attempts]
    attempt_tasks = [asyncio.create_task(execute_attempt(question, attempt)) for question, attempt in attempts]
    try:
        attempt_updates = list(await asyncio.gather(*attempt_tasks))
    except asyncio.CancelledError:
        for task in attempt_tasks:
            task.cancel()
        task_results = await asyncio.gather(*attempt_tasks, return_exceptions=True)
        attempt_updates = [result for result in task_results if isinstance(result, EvaluationCandidateAttemptUpdate)]
        terminal_attempt_ids = {update.attempt_id for update in attempt_updates}
        for question in run.questions:
            for attempt in question.candidate_attempts:
                if attempt.id not in terminal_attempt_ids:
                    attempt_updates.append(
                        EvaluationCandidateAttemptUpdate(
                            attempt_id=attempt.id,
                            status="failed",
                            error="Evaluation request was cancelled before completion",
                        )
                    )
        await asyncio.shield(
            EvaluationRunService.finish_run(
                run_id=run_id,
                owner_user_id=owner_user_id,
                attempt_updates=attempt_updates,
            )
        )
        raise

    await asyncio.shield(
        EvaluationRunService.finish_run(
            run_id=run_id,
            owner_user_id=owner_user_id,
            attempt_updates=attempt_updates,
        )
    )


@router.post("/runs", response_model=EvaluationRunResponse)
async def create_evaluation_run(
    request: EvaluationRunCreateRequest,
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> EvaluationRunResponse:
    """Run every question against the selected agent with each model override."""
    require_user_principal(current_user, detail="Evaluation runs require a user principal.")
    await _validate_run_agent(request.agent_id)
    current_user = await get_execution_principal(http_request, current_user)
    run_id = await EvaluationRunService.create_run(
        owner_user_id=current_user.user_id,
        questions=[
            EvaluationQuestionInput(
                question=item.question,
                expected_answer=item.expected_answer,
            )
            for item in request.questions
        ],
        agent_id=request.agent_id,
        model_ids=request.model_ids,
    )
    await _execute_evaluation_run(
        run_id=run_id,
        owner_user_id=current_user.user_id,
        current_user=current_user,
        credentials=credentials,
    )
    run = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=current_user.user_id)
    if run is None:
        raise RuntimeError(f"Evaluation run '{run_id}' disappeared after execution")
    return _evaluation_run_response(run)


@router.get("/runs", response_model=EvaluationRunListResponse)
async def list_evaluation_runs(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationRunListResponse:
    require_user_principal(current_user, detail="Evaluation runs require a user principal.")
    runs, total = await EvaluationRunService.list_runs(
        owner_user_id=current_user.user_id,
        limit=limit,
        offset=offset,
    )
    return EvaluationRunListResponse(
        runs=[_evaluation_run_response(run) for run in runs],
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + limit < total,
    )


@router.get("/runs/{run_id}", response_model=EvaluationRunResponse)
async def get_evaluation_run(
    run_id: str = Path(..., min_length=1),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> EvaluationRunResponse:
    require_user_principal(current_user, detail="Evaluation runs require a user principal.")
    run = await EvaluationRunService.get_run(run_id=run_id, owner_user_id=current_user.user_id)
    if run is None:
        raise HTTPException(status_code=404, detail=f"Evaluation run '{run_id}' was not found")
    return _evaluation_run_response(run)


@router.post("/{id}/chat")
async def chat_with_agent_for_eval(
    request: BaseAgentRequest,
    http_request: StarletteRequest = None,  # type: ignore[assignment]
    id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> Any:
    """Run one user-authorized evaluation turn through the ordinary chat executor."""
    require_user_principal(
        current_user,
        detail="Evaluation chat requires a user principal.",
    )
    current_user = await get_execution_principal(http_request, current_user)
    return await _chat_with_agent_impl(
        request=request,
        id=id,
        current_user=current_user,
        credentials=credentials,
        experiment_id=str(uuid4()),
        request_started_at=(
            http_request.scope.get(REQUEST_RECEIVED_AT_SCOPE_KEY) if http_request is not None else None
        ),
    )


@router.get("", response_model=ConversationListResponse)
async def list_evaluation_conversations(
    limit: int = Query(50, ge=1, le=100),
    offset: int = Query(0, ge=0),
    current_user: AuthenticatedPrincipal = Depends(get_current_principal),
) -> ConversationListResponse:
    """List the caller's persisted evaluation conversations."""
    require_user_principal(
        current_user,
        detail="Evaluation conversations require a user principal.",
    )

    conversations, total = await asyncio.gather(
        ConversationService.list_conversations(
            user_id=current_user.user_id,
            viewer_user_id=current_user.user_id,
            origin_type=EXPERIMENT_ORIGIN_TYPE,
            limit=limit,
            offset=offset,
        ),
        ConversationService.count_conversations(
            user_id=current_user.user_id,
            viewer_user_id=current_user.user_id,
            origin_type=EXPERIMENT_ORIGIN_TYPE,
        ),
    )

    return ConversationListResponse(
        conversations=[ConversationSummary(**_conversation_summary_payload(item)) for item in conversations],
        total=total,
        limit=limit,
        offset=offset,
        has_more=offset + limit < total,
    )
