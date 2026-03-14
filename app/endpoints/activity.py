"""
Unified Activity Endpoints.

This module provides activity timeline data aggregated across domains:
- POST /api/activity/timeline - Interleaved email + meeting activity items
"""

import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import BaseModel, Field

from app.endpoints.emails import RelatedEmailRecipient
from framework.middleware.auth0_middleware import Auth0User, get_current_user, security
from tools.graphql.client_singleton import get_graphql_client

logger = logging.getLogger(__name__)

SYNCLY_UUID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
SALESFORCE_ID_PATTERN = re.compile(r"^[A-Za-z0-9]{15}(?:[A-Za-z0-9]{3})?$")

router = APIRouter(
    prefix="/api/activity",
    tags=["activity"],
)

FETCH_RELATED_MEETINGS_QUERY = """
query SearchSynclyMeetings($input: SynclyMeetingSearchInput!) {
  searchSynclyMeetings(input: $input) {
    data {
      meetingId
      uuid
      name
      startDateTime
      endDateTime
      timezone
      source
      isRecurring
      isFullDay
      accounts {
        accountId
        accountName
      }
    }
    pagination {
      total
    }
  }
}
"""

MEETINGS_BATCH_ATTENDEES_QUERY = """
query MeetingsByUuids($uuids: [ID!]!) {
  meetingsByUuids(uuids: $uuids) {
    uuid
    sourceRecordId
    attendees {
      email
    }
  }
}
"""

MEETING_TIMELINE_DETAIL_QUERY = """
query MeetingTimelineDetail($uuid: ID!) {
  meeting(uuid: $uuid) {
    uuid
    attendees {
      email
    }
  }
}
"""

CONTACT_LOOKUP_QUERY = """
query GetSynclyContact($contactId: String!) {
  synclyContact(contactId: $contactId) {
    email
    accountId
  }
}
"""

ACCOUNT_ID_LOOKUP_QUERY = """
query ResolveSynclyAccountId($input: SynclyAccountSearchInput!) {
  searchSynclyAccounts(input: $input) {
    data {
      accountId
    }
  }
}
"""

SEARCH_EMAILS_TIMELINE_QUERY = """
query SearchSynclyEmails($input: SynclyEmailSearchInput!) {
  searchSynclyEmails(input: $input) {
    data {
      emailId
      subject
      direction
      messageTimestamp
      preview
      from { email }
      to { email }
    }
    pagination { total }
  }
}
"""


class ActivityTimelineItem(BaseModel):
    type: str
    id: str
    timestamp: str | None = None
    title: str | None = None
    snippet: str | None = None

    # Email fields
    message_id: str | None = None
    direction: str | None = None
    body_s3_key: str | None = None
    from_recipients: list[RelatedEmailRecipient] = Field(default_factory=list)
    to_recipients: list[RelatedEmailRecipient] = Field(default_factory=list)

    # Meeting fields
    meeting_uuid: str | None = None
    start_date_time: str | None = None
    end_date_time: str | None = None
    attendee_emails: list[str] = Field(default_factory=list)


class ActivityQueryRequest(BaseModel):
    account_id: str | None = None
    contact_id: str | None = None
    days: int = Field(default=60, ge=1, le=365)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0)
    types: list[str] | None = None


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None

    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=timezone.utc)

    return parsed.astimezone(timezone.utc)


def _timeline_sort_key(item: ActivityTimelineItem) -> datetime:
    parsed = _parse_dt(item.timestamp)
    if parsed is not None:
        return parsed
    return datetime.min.replace(tzinfo=timezone.utc)


async def _fetch_meeting_attendees_batch(
    *,
    client: Any,
    meeting_uuids: list[str],
    bearer_token: str | None,
) -> dict[str, set[str]]:
    """Batch-fetch attendee emails for multiple meeting UUIDs in a single query."""
    if not meeting_uuids:
        return {}
    result = await client.execute(
        "MeetingsByUuids",
        MEETINGS_BATCH_ATTENDEES_QUERY,
        variables={"uuids": meeting_uuids},
        profile="default",
        bearer_token_override=bearer_token,
    )
    payload = result.get("meetingsByUuids")
    if payload is None and isinstance(result.get("data"), dict):
        payload = result["data"].get("meetingsByUuids")
    if not isinstance(payload, list):
        return {}

    out: dict[str, set[str]] = {}
    for meeting in payload:
        if not isinstance(meeting, dict):
            continue
        uuid = str(meeting.get("uuid") or "").strip()
        source_record_id = str(meeting.get("sourceRecordId") or "").strip()
        if not uuid and not source_record_id:
            continue
        attendees = meeting.get("attendees") or []
        emails: set[str] = set()
        for attendee in attendees:
            if not isinstance(attendee, dict):
                continue
            email = str(attendee.get("email") or "").strip().lower()
            if email:
                emails.add(email)
        if uuid:
            out[uuid] = emails
        if source_record_id:
            out[source_record_id] = emails
    return out


async def _fetch_meeting_attendee_emails(
    *,
    client: Any,
    meeting_uuid: str,
    bearer_token: str | None,
) -> set[str]:
    """Fetch attendee emails for one meeting UUID/sourceRecordId."""
    result = await client.execute(
        "MeetingTimelineDetail",
        MEETING_TIMELINE_DETAIL_QUERY,
        variables={"uuid": meeting_uuid},
        profile="default",
        bearer_token_override=bearer_token,
    )
    payload = result.get("meeting")
    if payload is None and isinstance(result.get("data"), dict):
        payload = result["data"].get("meeting")
    if not isinstance(payload, dict):
        return set()

    attendees = payload.get("attendees") or []
    emails: set[str] = set()
    if isinstance(attendees, list):
        for attendee in attendees:
            if not isinstance(attendee, dict):
                continue
            email = str(attendee.get("email") or "").strip().lower()
            if email:
                emails.add(email)
    return emails


async def _fetch_meeting_attendees_with_fallback(
    *,
    client: Any,
    meeting_uuids: list[str],
    bearer_token: str | None,
) -> dict[str, set[str]]:
    """Use batch attendee lookup, then fall back to per-meeting lookups on failure."""
    if not meeting_uuids:
        return {}
    try:
        return await _fetch_meeting_attendees_batch(
            client=client,
            meeting_uuids=meeting_uuids,
            bearer_token=bearer_token,
        )
    except Exception as exc:
        logger.warning("Batch meeting attendee lookup failed, falling back to per-meeting queries: %s", exc)

    fallback_results = await asyncio.gather(
        *(
            _fetch_meeting_attendee_emails(
                client=client,
                meeting_uuid=meeting_uuid,
                bearer_token=bearer_token,
            )
            for meeting_uuid in meeting_uuids
        ),
        return_exceptions=True,
    )

    out: dict[str, set[str]] = {}
    for meeting_uuid, result in zip(meeting_uuids, fallback_results, strict=False):
        if isinstance(result, Exception):
            logger.debug(
                "Meeting detail fallback lookup failed for uuid=%s: %s",
                meeting_uuid,
                str(result),
            )
            continue
        out[meeting_uuid] = result
    return out


def _email_row_to_item(row: dict[str, Any]) -> ActivityTimelineItem:
    email_id = str(row.get("emailId") or row.get("messageId") or "").strip()
    return ActivityTimelineItem(
        type="email",
        id=email_id or str(row.get("id") or ""),
        timestamp=row.get("messageTimestamp"),
        title=row.get("subject"),
        snippet=row.get("preview") or row.get("snippet"),
        message_id=email_id or None,
        direction=row.get("direction"),
        body_s3_key=row.get("bodyS3Key"),
        from_recipients=[
            RelatedEmailRecipient(email=r.get("email")) for r in (row.get("from") or []) if isinstance(r, dict)
        ],
        to_recipients=[
            RelatedEmailRecipient(email=r.get("email")) for r in (row.get("to") or []) if isinstance(r, dict)
        ],
    )


def _meeting_row_to_item(
    row: dict[str, Any],
    meeting_uuid: str,
    attendee_emails: list[str],
) -> ActivityTimelineItem:
    start_date_time = row.get("startDateTime")
    return ActivityTimelineItem(
        type="meeting",
        id=meeting_uuid,
        timestamp=start_date_time,
        title=row.get("name"),
        meeting_uuid=meeting_uuid or None,
        start_date_time=start_date_time,
        end_date_time=row.get("endDateTime"),
        attendee_emails=attendee_emails,
    )


def _build_email_date_filters(days: int) -> list[dict[str, Any]]:
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=days)
    return [
        {"range": {"messageTimestamp": {"gte": start.isoformat()}}},
        {"range": {"messageTimestamp": {"lte": now.isoformat()}}},
    ]


def _parse_search_email_rows(result: dict[str, Any]) -> list[ActivityTimelineItem]:
    payload = (result.get("searchSynclyEmails") or {}) if isinstance(result, dict) else {}
    rows = payload.get("data") or []
    items: list[ActivityTimelineItem] = []
    for row in rows:
        if isinstance(row, dict):
            items.append(_email_row_to_item(row))
    return items


async def _fetch_emails_for_account(
    *,
    client: Any,
    account_id: str,
    days: int,
    limit: int,
    bearer_token: str | None,
) -> list[ActivityTimelineItem]:
    result = await client.execute(
        "SearchSynclyEmails",
        SEARCH_EMAILS_TIMELINE_QUERY,
        variables={
            "input": {
                "accountId": account_id,
                "filters": _build_email_date_filters(days),
                "sorting": {"field": "messageTimestamp", "order": "desc"},
                "limit": limit * 5,
                "offset": 0,
            }
        },
        profile="default",
        bearer_token_override=bearer_token,
    )
    return _parse_search_email_rows(result)


async def _fetch_emails_for_contact(
    *,
    client: Any,
    contact_email: str,
    days: int,
    limit: int,
    bearer_token: str | None,
) -> list[ActivityTimelineItem]:
    """Fetch emails where the contact appears as sender or recipient."""
    contact_lower = contact_email.lower()
    result = await client.execute(
        "SearchSynclyEmails",
        SEARCH_EMAILS_TIMELINE_QUERY,
        variables={
            "input": {
                "filters": [
                    *_build_email_date_filters(days),
                    {
                        "bool": {
                            "should": [
                                {"term": {"from.email": contact_lower}},
                                {"term": {"to.email": contact_lower}},
                                {"term": {"cc.email": contact_lower}},
                            ],
                            "minimum_should_match": 1,
                        }
                    },
                ],
                "sorting": {"field": "messageTimestamp", "order": "desc"},
                "limit": limit * 5,
                "offset": 0,
            }
        },
        profile="default",
        bearer_token_override=bearer_token,
    )
    return _parse_search_email_rows(result)


async def _fetch_meetings_for_account(
    *,
    client: Any,
    account_id: str,
    days: int,
    limit: int,
    bearer_token: str | None,
) -> list[ActivityTimelineItem]:
    now = datetime.now(timezone.utc)
    start = now - timedelta(days=days)
    result = await client.execute(
        "SearchSynclyMeetings",
        FETCH_RELATED_MEETINGS_QUERY,
        variables={
            "input": {
                "accountId": account_id,
                "filters": [
                    {"range": {"startDateTime": {"gte": start.isoformat()}}},
                    {"range": {"startDateTime": {"lte": now.isoformat()}}},
                    {"term": {"isFullDay": False}},
                ],
                "sorting": {"field": "startDateTime", "order": "desc"},
                "limit": limit,
            }
        },
        profile="default",
        bearer_token_override=bearer_token,
    )
    search_payload = (result.get("searchSynclyMeetings") or {}) if isinstance(result, dict) else {}
    meeting_rows = search_payload.get("data") or []
    meeting_rows_by_uuid: dict[str, dict[str, Any]] = {}
    for row in meeting_rows:
        if not isinstance(row, dict):
            continue
        meeting_uuid = str(row.get("uuid") or row.get("meetingId") or "").strip()
        if not meeting_uuid or meeting_uuid in meeting_rows_by_uuid:
            continue
        meeting_rows_by_uuid[meeting_uuid] = row

    meeting_attendees_by_uuid = await _fetch_meeting_attendees_with_fallback(
        client=client,
        meeting_uuids=list(meeting_rows_by_uuid.keys()),
        bearer_token=bearer_token,
    )

    items: list[ActivityTimelineItem] = []
    for meeting_uuid, row in meeting_rows_by_uuid.items():
        attendee_emails = sorted(meeting_attendees_by_uuid.get(meeting_uuid, set()))
        items.append(_meeting_row_to_item(row, meeting_uuid, attendee_emails))
    return items


async def _fetch_meetings_for_contact(
    *,
    client: Any,
    account_id: str,
    contact_email: str,
    days: int,
    limit: int,
    bearer_token: str | None,
) -> list[ActivityTimelineItem]:
    """Fetch account meetings, then keep only those where the contact is an attendee."""
    all_meetings = await _fetch_meetings_for_account(
        client=client,
        account_id=account_id,
        days=days,
        limit=limit * 3,
        bearer_token=bearer_token,
    )
    contact_lower = contact_email.lower()
    return [m for m in all_meetings if contact_lower in {e.lower() for e in m.attendee_emails}]


async def _resolve_contact(
    *,
    client: Any,
    contact_id: str,
    bearer_token: str | None,
) -> tuple[str, str]:
    """Return (contact_email, account_id) for a contact, or raise 400."""
    result = await client.execute(
        "GetSynclyContact",
        CONTACT_LOOKUP_QUERY,
        variables={"contactId": contact_id},
        profile="default",
        bearer_token_override=bearer_token,
    )
    payload = result.get("synclyContact")
    if payload is None and isinstance(result.get("data"), dict):
        payload = result["data"].get("synclyContact")
    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail=f"Contact '{contact_id}' not found")
    email = str(payload.get("email") or "").strip().lower()
    account_id = str(payload.get("accountId") or "").strip()
    if not email:
        raise HTTPException(
            status_code=400,
            detail=f"Contact '{contact_id}' has no email address",
        )
    return email, account_id


async def _resolve_account_id(
    *,
    client: Any,
    account_id: str,
    bearer_token: str | None,
) -> str:
    normalized_account_id = account_id.strip()
    if not normalized_account_id:
        raise HTTPException(status_code=400, detail="Account ID is required")

    if SYNCLY_UUID_PATTERN.fullmatch(normalized_account_id):
        return normalized_account_id

    if not SALESFORCE_ID_PATTERN.fullmatch(normalized_account_id):
        return normalized_account_id

    result = await client.execute(
        "ResolveSynclyAccountId",
        ACCOUNT_ID_LOOKUP_QUERY,
        variables={
            "input": {
                "filters": {
                    "bool": {
                        "should": [
                            {"term": {"externalIds.salesforce": normalized_account_id}},
                        ],
                        "minimum_should_match": 1,
                    }
                },
                "limit": 1,
            }
        },
        profile="default",
        bearer_token_override=bearer_token,
    )
    payload = result.get("searchSynclyAccounts")
    if payload is None and isinstance(result.get("data"), dict):
        payload = result["data"].get("searchSynclyAccounts")
    if not isinstance(payload, dict):
        raise HTTPException(
            status_code=400,
            detail=f"Account '{normalized_account_id}' could not be resolved",
        )

    rows = payload.get("data") or []
    if not isinstance(rows, list) or not rows:
        raise HTTPException(status_code=400, detail=f"Account '{normalized_account_id}' not found")

    resolved_account_id = str(rows[0].get("accountId") or "").strip()
    if not resolved_account_id:
        raise HTTPException(
            status_code=400,
            detail=f"Account '{normalized_account_id}' could not be resolved",
        )

    return resolved_account_id


@router.post("/timeline", response_model=list[ActivityTimelineItem])
async def query_activity_timeline(
    request: ActivityQueryRequest,
    _current_user: Auth0User = Depends(get_current_user),
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
):
    """Fetch interleaved email + meeting activity timeline items.

    Exactly one of account_id or contact_id must be provided.
    """
    account_id = str(request.account_id or "").strip()
    contact_id = str(request.contact_id or "").strip()

    if bool(account_id) == bool(contact_id):
        raise HTTPException(
            status_code=400,
            detail="Provide exactly one of account_id or contact_id",
        )

    requested_types = {str(t).strip().lower() for t in (request.types or []) if str(t).strip()}
    if not requested_types:
        requested_types = {"email", "meeting"}
    include_emails = "email" in requested_types
    include_meetings = "meeting" in requested_types

    client = await get_graphql_client()
    if client is None:
        raise HTTPException(status_code=503, detail="Activity service not available")
    bearer_token = credentials.credentials if credentials else None

    contact_email: str | None = None
    try:
        if contact_id:
            contact_email, resolved_account_id = await _resolve_contact(
                client=client,
                contact_id=contact_id,
                bearer_token=bearer_token,
            )
            account_id = resolved_account_id
        else:
            account_id = await _resolve_account_id(
                client=client,
                account_id=account_id,
                bearer_token=bearer_token,
            )
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Activity timeline scope resolution failed", exc_info=True)
        raise HTTPException(status_code=502, detail="Failed to load activity timeline data") from exc

    try:
        timeline: list[ActivityTimelineItem] = []
        domain_errors: dict[str, str] = {}

        fetch_coros: dict[str, Any] = {}
        if include_emails:
            fetch_coros["email"] = (
                _fetch_emails_for_contact(
                    client=client,
                    contact_email=contact_email,
                    days=request.days,
                    limit=request.limit,
                    bearer_token=bearer_token,
                )
                if contact_email
                else _fetch_emails_for_account(
                    client=client,
                    account_id=account_id,
                    days=request.days,
                    limit=request.limit,
                    bearer_token=bearer_token,
                )
            )
        if include_meetings and account_id:
            fetch_coros["meeting"] = (
                _fetch_meetings_for_contact(
                    client=client,
                    account_id=account_id,
                    contact_email=contact_email,
                    days=request.days,
                    limit=request.limit,
                    bearer_token=bearer_token,
                )
                if contact_email
                else _fetch_meetings_for_account(
                    client=client,
                    account_id=account_id,
                    days=request.days,
                    limit=request.limit,
                    bearer_token=bearer_token,
                )
            )

        if fetch_coros:
            results = await asyncio.gather(*fetch_coros.values(), return_exceptions=True)
            for domain, result in zip(fetch_coros.keys(), results, strict=True):
                if isinstance(result, Exception):
                    domain_errors[domain] = str(result)
                    logger.error("Activity timeline %s query failed", domain, exc_info=result)
                else:
                    timeline.extend(result)

        if domain_errors:
            logger.warning("Activity timeline partial failure", extra={"domain_errors": domain_errors})
            if not timeline:
                raise HTTPException(
                    status_code=502,
                    detail="Failed to load activity timeline data",
                )

        timeline.sort(key=_timeline_sort_key, reverse=True)
        return timeline[request.offset : request.offset + request.limit]
    except HTTPException:
        raise
    except Exception as exc:
        logger.error("Activity timeline failed unexpectedly", exc_info=True)
        raise HTTPException(status_code=500, detail="Failed to load activity timeline data") from exc
