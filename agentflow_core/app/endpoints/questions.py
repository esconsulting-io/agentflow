"""
Question API endpoints for structured ask_question responses.
"""

from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, Path
from pydantic import BaseModel, Field

from agentflow_core.agents.nonblocking_questions import answer_nonblocking_question
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import RESOURCE_ACCESS, authorize
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.chat_runs.question_manager import get_question_manager
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.models.question_models import QuestionPermissionError

router = APIRouter(
    prefix="/questions",
    tags=["questions"],
)


class QuestionResponseRequest(BaseModel):
    """Request payload for responding to a pending question."""

    answers: dict[str, str | list[str]] = Field(
        ...,
        description=(
            "Question ID to selected option ID(s) or freeform text. Send an empty object to skip the request."
        ),
    )


class QuestionAnswerReceipt(BaseModel):
    success: Literal[True]
    question_id: str
    responder: str
    status: Literal["answered", "skipped"]


@router.post("/{question_id}/respond", response_model=QuestionAnswerReceipt, dependencies=[authorize(RESOURCE_ACCESS)])
async def respond_to_question(
    response_data: QuestionResponseRequest,
    question_id: str = Path(..., description="Question request ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> QuestionAnswerReceipt:
    """
    Answer a structured question, or skip a pending request.

    A live blocking request resolves its waiting tool call. Otherwise the id
    may name a durable non-blocking question, answered exactly once.
    """
    manager = get_question_manager()
    skipped = not response_data.answers
    try:
        success = await manager.respond_to_question(
            request_id=question_id,
            responder=current_user.user_id,
            answers=response_data.answers,
            skipped=skipped,
        )
        if not success:
            success = await answer_nonblocking_question(
                request_id=question_id,
                responder=current_user.user_id,
                answers=response_data.answers,
                principal=current_user,
            )
    except QuestionPermissionError:
        raise ApiError(403, ErrorCode.QUESTION_RESPONSE_DENIED, "Not authorized to respond to this question") from None
    except ValueError as e:
        raise ApiError(400, ErrorCode.QUESTION_RESPONSE_INVALID, str(e)) from e

    if not success:
        raise ApiError(404, ErrorCode.QUESTION_CLOSED, "Question request not found, expired, or already processed")

    return QuestionAnswerReceipt(
        success=True,
        question_id=question_id,
        responder=current_user.user_id,
        status="skipped" if skipped else "answered",
    )
