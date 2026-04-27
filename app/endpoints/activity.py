"""
Unified Activity Endpoints.

This module provides activity timeline data aggregated across domains:
- POST /api/activity/timeline - Interleaved email + meeting activity items
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from app.middleware.auth0_middleware import Auth0User, get_current_user, security
from framework.services.activity_timeline_service import (
    ActivityTimelineError,
    ActivityTimelineItem,
    _fetch_meeting_attendee_emails,
    _fetch_meeting_attendees_batch,
    _fetch_meeting_attendees_with_fallback,
    _parse_dt,
    fetch_activity_timeline,
)
from framework.services.graphql_client import get_graphql_client

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/activity",
    tags=["activity"],
)


class ActivityQueryRequest(BaseModel):
    account_id: str | None = None
    contact_id: str | None = None
    days: int = Field(default=60, ge=1, le=365)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)
    types: list[str] | None = None


@router.post("/timeline", response_model=list[ActivityTimelineItem])
async def query_activity_timeline(
    request: ActivityQueryRequest,
    _current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> list[ActivityTimelineItem]:
    """Fetch interleaved email + meeting activity timeline items."""
    account_id = (request.account_id or "").strip()
    contact_id = (request.contact_id or "").strip()

    if bool(account_id) == bool(contact_id):
        raise HTTPException(
            status_code=400,
            detail="Provide exactly one of account_id or contact_id",
        )

    client = await get_graphql_client()
    if client is None:
        raise HTTPException(status_code=503, detail="Activity service not available")

    bearer_token = credentials.credentials if credentials else None
    try:
        result = await fetch_activity_timeline(
            client=client,
            bearer_token=bearer_token,
            account_id=account_id,
            contact_id=contact_id,
            types=request.types,
            days=request.days,
            limit=request.limit,
            offset=request.offset,
        )
    except ActivityTimelineError as exc:
        if exc.status_code >= 500:
            logger.warning("Activity timeline service failure", exc_info=True)
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    except Exception as exc:
        logger.error("Activity timeline failed unexpectedly", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to load activity timeline data") from exc

    return result.items


__all__ = [
    "ActivityQueryRequest",
    "ActivityTimelineItem",
    "_fetch_meeting_attendee_emails",
    "_fetch_meeting_attendees_batch",
    "_fetch_meeting_attendees_with_fallback",
    "_parse_dt",
    "query_activity_timeline",
]
