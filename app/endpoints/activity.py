"""
Unified Activity Endpoints.

This module provides activity timeline data aggregated across domains:
- POST /api/activity/timeline - Interleaved email + meeting activity items
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field, field_validator

from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user, security
from framework.services.activity_timeline_service import (
    ACTIVITY_INTEGRATION_UNAVAILABLE_DETAIL,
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

    @field_validator("account_id", "contact_id")
    @classmethod
    def validate_optional_ids(cls, value: str | None, info) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not value:
            raise ValueError(f"{info.field_name} cannot be empty")
        if value != value.strip():
            raise ValueError(f"{info.field_name} cannot include leading or trailing whitespace")
        return value


@router.post("/timeline", response_model=list[ActivityTimelineItem])
async def query_activity_timeline(
    request: ActivityQueryRequest,
    _current_user: AuthenticatedPrincipal = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
) -> list[ActivityTimelineItem]:
    """Fetch interleaved email + meeting activity timeline items."""
    account_id = request.account_id or ""
    contact_id = request.contact_id or ""

    if bool(account_id) == bool(contact_id):
        raise HTTPException(
            status_code=400,
            detail="Provide exactly one of account_id or contact_id",
        )

    client = await get_graphql_client()
    if client is None:
        raise HTTPException(status_code=503, detail=ACTIVITY_INTEGRATION_UNAVAILABLE_DETAIL)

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
            logger.warning(f"Activity timeline service failure: status_code={exc.status_code} detail={exc.detail}")
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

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
