"""Meeting-related REST endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel

from app.endpoints.principal_guards import require_user_principal
from app.middleware.auth0_middleware import Auth0User, get_current_principal, security
from framework.logging.enhanced_logger import get_logger
from tools.meetings.transcript_summary import (
    NoTranscriptError,
    TranscriptNotFoundError,
    TranscriptPendingError,
    summarize_transcript,
)

router = APIRouter(prefix="/meetings", tags=["meetings"])
logger = get_logger()


class SummarizeTranscriptRequest(BaseModel):
    meeting_id: str
    force: bool = False
    linked_accounts_context: dict | None = None


class SummarizeTranscriptResponse(BaseModel):
    success: bool
    summary: str | None = None
    action_items: list | None = None
    risks: list | None = None
    message: str = ""


@router.post("/summarize-transcript", response_model=SummarizeTranscriptResponse)
async def summarize_transcript_endpoint(
    request: SummarizeTranscriptRequest,
    user: Auth0User = Depends(get_current_principal),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> SummarizeTranscriptResponse:
    from app.endpoints.request_context import set_request_tool_context

    require_user_principal(user, detail="This endpoint requires a user principal.")
    await set_request_tool_context(current_user=user, credentials=credentials)

    try:
        result = await summarize_transcript(
            request.meeting_id,
            force=request.force,
            linked_accounts_context=request.linked_accounts_context,
        )
    except TranscriptNotFoundError as exc:
        raise HTTPException(status_code=404, detail="Meeting not found.") from exc
    except (NoTranscriptError, TranscriptPendingError) as exc:
        raise HTTPException(status_code=404, detail="No transcript available for this meeting.") from exc
    except Exception as exc:
        logger.exception(
            "Transcript summarization failed",
            event="transcript_summarization_failed",
            data={"meeting_id": request.meeting_id},
        )
        raise HTTPException(status_code=502, detail="Transcript summarization failed.") from exc

    return SummarizeTranscriptResponse(
        success=True,
        summary=result.get("summary"),
        action_items=result.get("action_items"),
        risks=result.get("risks"),
        message="Transcript summarized successfully.",
    )
