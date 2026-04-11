"""Meeting-related REST endpoints."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel

from app.endpoints.principal_guards import require_user_principal
from framework.logging.enhanced_logger import get_logger
from framework.middleware.auth0_middleware import Auth0User, get_current_principal, security

router = APIRouter(prefix="/api/meetings", tags=["meetings"])
logger = get_logger()


class SummarizeTranscriptRequest(BaseModel):
    meeting_id: str
    force: bool = False


class SummarizeTranscriptResponse(BaseModel):
    success: bool
    summary: str | None = None
    action_items: list | None = None
    risks: list | None = None
    message: str = ""


@router.post("/summarize-transcript", response_model=SummarizeTranscriptResponse)
async def summarize_transcript(
    request: SummarizeTranscriptRequest,
    user: Auth0User = Depends(get_current_principal),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> SummarizeTranscriptResponse:
    from app.endpoints.request_context import set_request_tool_context
    from tools.meetings.transcript_summary import summarize_transcript as run_summarize

    require_user_principal(user, detail="This endpoint requires a user principal.")
    set_request_tool_context(current_user=user, credentials=credentials)

    try:
        result = await run_summarize(request.meeting_id, force=request.force)
    except Exception as exc:
        logger.exception("Transcript summarization failed for meeting %s", request.meeting_id)
        raise HTTPException(status_code=502, detail="Transcript summarization failed.") from exc

    if not result:
        raise HTTPException(status_code=404, detail="No transcript found for this meeting.")

    return SummarizeTranscriptResponse(
        success=True,
        summary=result.get("summary"),
        action_items=result.get("action_items"),
        risks=result.get("risks"),
        message="Transcript summarized successfully.",
    )
