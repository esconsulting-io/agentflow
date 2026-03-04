"""
Question API endpoints for structured ask_question responses.
"""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, Field

from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_user
from framework.models.question_models import QuestionPermissionError
from framework.services.question_manager import get_question_manager

logger = get_logger()

router = APIRouter(
    prefix="/api/questions",
    tags=["questions"],
)


class QuestionResponseRequest(BaseModel):
    """Request payload for responding to a pending question."""

    answers: dict[str, str | list[str]] = Field(
        ...,
        description="Question ID to selected option ID(s) or freeform text",
    )


@router.post("/{question_id}/respond")
async def respond_to_question(
    response_data: QuestionResponseRequest,
    question_id: str = Path(..., description="Question request ID"),
    current_user: Auth0User = Depends(get_current_user),
) -> dict[str, Any]:
    """
    Submit answers to a pending structured question request.
    """
    if not response_data.answers:
        raise HTTPException(status_code=400, detail="answers must include at least one question response")

    manager = get_question_manager()
    try:
        success = await manager.respond_to_question(
            request_id=question_id,
            responder=current_user.auth0_user_id,
            answers=response_data.answers,
        )
    except QuestionPermissionError:
        raise HTTPException(status_code=403, detail="Not authorized to respond to this question") from None
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.error("Failed to respond to question %s: %s", question_id, e)
        raise HTTPException(status_code=500, detail=str(e)) from e

    if not success:
        raise HTTPException(status_code=404, detail="Question request not found, expired, or already processed")

    return {
        "success": True,
        "question_id": question_id,
        "responder": current_user.auth0_user_id,
        "status": "answered",
    }
