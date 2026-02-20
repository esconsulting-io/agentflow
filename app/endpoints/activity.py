"""
Unified Activity Endpoints.

This module provides activity timeline data aggregated across domains:
- POST /api/activity/timeline - Interleaved email + meeting activity items
"""

from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from framework.middleware.auth0_middleware import Auth0User, get_current_user, security
from tools.graphql.client_singleton import get_graphql_client
import logging

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/api/activity",
    tags=["activity"],
)

FETCH_RELATED_EMAILS_QUERY = """
query FetchEmails($input: FetchEmailsInput) {
  fetchEmails(input: $input) {
    id
    messageId
    subject
    messageTimestamp
    direction
    from {
      email
    }
    to {
      email
    }
  }
}
"""

FETCH_RELATED_MEETINGS_QUERY = """
query CalendarSearch($query: CalendarSearchInput) {
  calendarSearch(query: $query) {
    uuid
    name
    startDateTime
    endDateTime
    timezone
    attendees {
      email
    }
  }
}
"""


class RelatedEmailRecipient(BaseModel):
    email: str | None = None


class ActivityTimelineItem(BaseModel):
    type: str
    id: str
    timestamp: str | None = None
    title: str | None = None
    snippet: str | None = None

    # Email fields
    message_id: str | None = None
    direction: str | None = None
    from_recipients: list[RelatedEmailRecipient] = Field(default_factory=list)
    to_recipients: list[RelatedEmailRecipient] = Field(default_factory=list)

    # Meeting fields
    meeting_uuid: str | None = None
    start_date_time: str | None = None
    end_date_time: str | None = None
    attendee_emails: list[str] = Field(default_factory=list)


class ActivityQueryRequest(BaseModel):
    account_id: str | None = None
    account_ids: list[str] | None = None
    sender_email: str | None = None
    sender_emails: list[str] | None = None
    recipient_email: str | None = None
    recipient_emails: list[str] | None = None
    days: int = Field(default=60, ge=1, le=365)
    limit: int = Field(default=20, ge=1, le=100)
    direction: str | None = None
    offset: int = Field(default=0, ge=0)
    types: list[str] | None = None


def _normalize_ids(values: list[str] | None) -> list[str]:
    if not values:
        return []
    return [value.strip() for value in values if isinstance(value, str) and value.strip()]


def _normalize_emails(values: list[str] | None) -> list[str]:
    if not values:
        return []
    return [
        value.strip().lower()
        for value in values
        if isinstance(value, str) and value.strip()
    ]


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        # Handles both Z and offset timestamps.
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except Exception:
        return None


@router.post("/timeline", response_model=list[ActivityTimelineItem])
async def query_activity_timeline(
    request: ActivityQueryRequest,
    _current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Fetch interleaved email + meeting activity timeline items."""
    logger.warning(
        "Activity timeline request: account_ids=%s recipient_emails=%s sender_emails=%s types=%s days=%s",
        request.account_ids, request.recipient_emails, request.sender_emails, request.types, request.days,
    )
    account_ids = _normalize_ids(request.account_ids)
    if request.account_id and request.account_id.strip():
        account_ids.append(request.account_id.strip())
    account_ids = list(dict.fromkeys(account_ids))

    recipient_emails = _normalize_emails(request.recipient_emails)
    if request.recipient_email and request.recipient_email.strip():
        recipient_emails.append(request.recipient_email.strip().lower())
    recipient_emails = list(dict.fromkeys(recipient_emails))

    sender_emails = _normalize_emails(request.sender_emails)
    if request.sender_email and request.sender_email.strip():
        sender_emails.append(request.sender_email.strip().lower())
    sender_emails = list(dict.fromkeys(sender_emails))

    current_user_email = (_current_user.email or "").strip().lower()
    if not account_ids and not recipient_emails and not sender_emails and current_user_email:
        sender_emails = [current_user_email]

    if not recipient_emails and not sender_emails:
        raise HTTPException(
            status_code=400,
            detail="At least one recipient_email(s) or sender_email(s) is required",
        )

    requested_types = {str(t).strip().lower() for t in (request.types or []) if str(t).strip()}
    if not requested_types:
        requested_types = {"email", "meeting"}
    include_emails = "email" in requested_types
    include_meetings = "meeting" in requested_types

    client = await get_graphql_client()
    if client is None:
        raise HTTPException(status_code=503, detail="Activity service not available")

    try:
        timeline: list[ActivityTimelineItem] = []
        domain_errors: dict[str, str] = {}

        if include_emails:
            try:
                counterpart_emails = set(recipient_emails + sender_emails)

                fetch_input: dict[str, object] = {
                    "days": request.days,
                    "limit": request.limit * 5,
                    "offset": 0,
                }
                if request.direction and request.direction.strip():
                    fetch_input["direction"] = request.direction.strip().upper()

                logger.warning("Activity email query input: %s", fetch_input)
                result = await client.execute(
                    "FetchEmails",
                    FETCH_RELATED_EMAILS_QUERY,
                    variables={"input": fetch_input},
                    profile="default",
                    bearer_token_override=credentials.credentials if credentials else None,
                )
                payload = result.get("fetchEmails")
                if payload is None and isinstance(result.get("data"), dict):
                    payload = result["data"].get("fetchEmails")
                logger.warning("Activity email query payload type=%s count=%s",
                               type(payload).__name__, len(payload) if isinstance(payload, list) else "N/A")

                if isinstance(payload, list):
                    for row in payload:
                        if not isinstance(row, dict):
                            continue

                        row_emails: set[str] = set()
                        for recipient in (row.get("from") or []):
                            if isinstance(recipient, dict):
                                email = (recipient.get("email") or "").strip().lower()
                                if email:
                                    row_emails.add(email)
                        for recipient in (row.get("to") or []):
                            if isinstance(recipient, dict):
                                email = (recipient.get("email") or "").strip().lower()
                                if email:
                                    row_emails.add(email)

                        if counterpart_emails and not row_emails.intersection(counterpart_emails):
                            continue

                        message_id = str(row.get("messageId") or "").strip()
                        timeline.append(
                            ActivityTimelineItem(
                                type="email",
                                id=message_id or str(row.get("id") or ""),
                                timestamp=row.get("messageTimestamp"),
                                title=row.get("subject"),
                                message_id=message_id or None,
                                direction=row.get("direction"),
                                from_recipients=[
                                    RelatedEmailRecipient(email=r.get("email"))
                                    for r in (row.get("from") or [])
                                    if isinstance(r, dict)
                                ],
                                to_recipients=[
                                    RelatedEmailRecipient(email=r.get("email"))
                                    for r in (row.get("to") or [])
                                    if isinstance(r, dict)
                                ],
                            )
                        )
            except Exception as exc:
                domain_errors["email"] = str(exc)
                logger.error("Activity timeline email query failed", exc_info=True)

        if include_meetings:
            try:
                attendee_filters = {
                    email.lower().strip()
                    for email in (recipient_emails + sender_emails)
                    if isinstance(email, str) and email.strip()
                }
                if not attendee_filters:
                    logger.warning("Activity meeting query skipped due to empty attendee filters")
                    raise HTTPException(
                        status_code=400,
                        detail="Meeting timeline requires recipient_email(s) or sender_email(s)",
                    )

                now = datetime.now(timezone.utc)
                start = now - timedelta(days=request.days)
                base_query: dict[str, object] = {
                    "startDateTime": start.isoformat(),
                    "endDateTime": now.isoformat(),
                    "fullDay": False,
                    "externalOnly": False,
                    "internalOnly": False,
                    "limit": request.limit,
                }

                merged_meeting_rows: dict[str, dict[str, Any]] = {}

                async def execute_meeting_and_merge(query_payload: dict[str, object]) -> None:
                    result = await client.execute(
                        "CalendarSearch",
                        FETCH_RELATED_MEETINGS_QUERY,
                        variables={"query": query_payload},
                        profile="default",
                        bearer_token_override=credentials.credentials if credentials else None,
                    )
                    payload = result.get("calendarSearch")
                    if payload is None and isinstance(result.get("data"), dict):
                        payload = result["data"].get("calendarSearch")
                    if not isinstance(payload, list):
                        return
                    for row in payload:
                        if not isinstance(row, dict):
                            continue
                        meeting_uuid = str(row.get("uuid") or "").strip()
                        if meeting_uuid:
                            merged_meeting_rows[meeting_uuid] = row

                # CalendarSearchInput does not support attendeeEmail. Fetch once and filter locally.
                await execute_meeting_and_merge(dict(base_query))

                for row in merged_meeting_rows.values():
                    meeting_uuid = str(row.get("uuid") or "").strip()
                    start_date_time = row.get("startDateTime")
                    attendee_emails = [
                        str(attendee.get("email") or "").strip()
                        for attendee in (row.get("attendees") or [])
                        if isinstance(attendee, dict) and str(attendee.get("email") or "").strip()
                    ]
                    if attendee_filters:
                        attendee_set = {email.lower() for email in attendee_emails}
                        if attendee_set.isdisjoint(attendee_filters):
                            continue
                    timeline.append(
                        ActivityTimelineItem(
                            type="meeting",
                            id=meeting_uuid,
                            timestamp=start_date_time,
                            title=row.get("name"),
                            meeting_uuid=meeting_uuid or None,
                            start_date_time=start_date_time,
                            end_date_time=row.get("endDateTime"),
                            attendee_emails=attendee_emails,
                        )
                    )
            except Exception as exc:
                domain_errors["meeting"] = str(exc)
                logger.error("Activity timeline meeting query failed", exc_info=True)

        if domain_errors:
            logger.warning("Activity timeline partial failure", extra={"domain_errors": domain_errors})

        logger.warning("Activity timeline total items before sort: emails=%d meetings=%d",
                    sum(1 for i in timeline if i.type == "email"),
                    sum(1 for i in timeline if i.type == "meeting"))
        timeline.sort(
            key=lambda item: _parse_dt(item.timestamp) or datetime.min.replace(tzinfo=timezone.utc),
            reverse=True,
        )
        return timeline[request.offset : request.offset + request.limit]
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Activity timeline failed unexpectedly", exc_info=True)
        return []
