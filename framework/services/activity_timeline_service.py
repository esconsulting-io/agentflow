"""
Activity timeline service.

Fetches interleaved email and meeting activity without depending on the HTTP
endpoint layer, so tools and API routes can share the same runtime behavior.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import logging
import re
from typing import Any

from pydantic import BaseModel, Field

from framework.exceptions import ToolError
from framework.security.redaction import redact_text
from framework.services.graphql_client import is_graphql_service_unavailable_error

logger = logging.getLogger(__name__)

ACTIVITY_INTEGRATION_UNAVAILABLE_DETAIL = "Syncly activity timeline integration is unavailable."
_ACTIVITY_INTEGRATION_INVALID_RESPONSE_DETAIL = "Syncly activity timeline integration returned an invalid response."

SYNCLY_UUID_PATTERN = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)
SALESFORCE_ID_PATTERN = re.compile(r"^[A-Za-z0-9]{15}(?:[A-Za-z0-9]{3})?$")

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
      customFields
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

ACCOUNT_ID_LOOKUP_QUERY = """
query ResolveSynclyAccountId($input: SynclyAccountSearchInput!) {
  searchSynclyAccounts(input: $input) {
    data {
      accountId
    }
  }
}
"""

CONTACT_LOOKUP_QUERY = """
query GetSynclyContact($contactId: String!) {
  synclyContact(contactId: $contactId) {
    id
    firstName
    lastName
    email
    title
    phone
    accountId
    sourceRecord
    customFields
    metrics
    externalIds
    createdAt
    updatedAt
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


class ActivityTimelineError(Exception):
    """Domain error that callers map to transport-appropriate failures."""

    def __init__(self, detail: str, *, status_code: int = 400) -> None:
        super().__init__(detail)
        self.detail = detail
        self.status_code = status_code


def _activity_timeline_dependency_error(exc: Exception) -> ActivityTimelineError:
    if isinstance(exc, ToolError) and is_graphql_service_unavailable_error(exc):
        return ActivityTimelineError(ACTIVITY_INTEGRATION_UNAVAILABLE_DETAIL, status_code=503)
    return ActivityTimelineError(_ACTIVITY_INTEGRATION_INVALID_RESPONSE_DETAIL, status_code=502)


class ActivityTimelineRecipient(BaseModel):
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
    body_s3_key: str | None = None
    from_recipients: list[ActivityTimelineRecipient] = Field(default_factory=list)
    to_recipients: list[ActivityTimelineRecipient] = Field(default_factory=list)

    # Meeting fields
    meeting_uuid: str | None = None
    start_date_time: str | None = None
    end_date_time: str | None = None
    attendee_emails: list[str] = Field(default_factory=list)


class ActivityTimelineResult(BaseModel):
    items: list[ActivityTimelineItem]
    total: int
    scope: str
    scope_id: str
    types: list[str]
    days: int


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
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
        idempotent=True,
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
        idempotent=True,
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
    except (ConnectionError, TimeoutError, ValueError, RuntimeError) as exc:
        logger.warning(f"Batch meeting attendee lookup failed, falling back to per-meeting queries: {exc}")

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
            logger.debug(f"Meeting detail fallback lookup failed for uuid={meeting_uuid}: {result}")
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
            ActivityTimelineRecipient(email=r.get("email")) for r in (row.get("from") or []) if isinstance(r, dict)
        ],
        to_recipients=[
            ActivityTimelineRecipient(email=r.get("email")) for r in (row.get("to") or []) if isinstance(r, dict)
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
        idempotent=True,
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
        idempotent=True,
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
        idempotent=True,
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
    """Return (contact_email, account_id) for a contact."""
    result = await client.execute(
        "GetSynclyContact",
        CONTACT_LOOKUP_QUERY,
        variables={"contactId": contact_id},
        profile="default",
        bearer_token_override=bearer_token,
        idempotent=True,
    )
    payload = result.get("synclyContact")
    if payload is None and isinstance(result.get("data"), dict):
        payload = result["data"].get("synclyContact")
    if not isinstance(payload, dict):
        raise ActivityTimelineError(f"Contact '{contact_id}' not found")
    email = str(payload.get("email") or "").strip().lower()
    account_id = str(payload.get("accountId") or "").strip()
    if not email:
        raise ActivityTimelineError(f"Contact '{contact_id}' has no email address")
    return email, account_id


async def _resolve_account_id(
    *,
    client: Any,
    account_id: str,
    bearer_token: str | None,
) -> str:
    normalized_account_id = account_id.strip()
    if not normalized_account_id:
        raise ActivityTimelineError("Account ID is required")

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
        idempotent=True,
    )
    payload = result.get("searchSynclyAccounts")
    if payload is None and isinstance(result.get("data"), dict):
        payload = result["data"].get("searchSynclyAccounts")
    if not isinstance(payload, dict):
        raise ActivityTimelineError(f"Account '{normalized_account_id}' could not be resolved")

    rows = payload.get("data") or []
    if not isinstance(rows, list) or not rows:
        raise ActivityTimelineError(f"Account '{normalized_account_id}' not found")

    resolved_account_id = str(rows[0].get("accountId") or "").strip()
    if not resolved_account_id:
        raise ActivityTimelineError(f"Account '{normalized_account_id}' could not be resolved")

    return resolved_account_id


def _requested_activity_types(types: list[str] | None) -> set[str]:
    requested_types = {t.strip().lower() for t in (types or []) if t.strip()}
    return requested_types or {"email", "meeting"}


async def fetch_activity_timeline(
    *,
    client: Any,
    bearer_token: str | None,
    account_id: str | None = None,
    contact_id: str | None = None,
    types: list[str] | None = None,
    days: int = 60,
    limit: int = 20,
    offset: int = 0,
) -> ActivityTimelineResult:
    """Fetch interleaved email and meeting activity for an account or contact."""
    account_id = (account_id or "").strip()
    contact_id = (contact_id or "").strip()

    if bool(account_id) == bool(contact_id):
        raise ActivityTimelineError("Provide exactly one of account_id or contact_id")

    requested_types = _requested_activity_types(types)
    include_emails = "email" in requested_types
    include_meetings = "meeting" in requested_types

    contact_email: str | None = None
    try:
        if contact_id:
            contact_email, resolved_account_id = await _resolve_contact(
                client=client,
                contact_id=contact_id,
                bearer_token=bearer_token,
            )
            account_id = resolved_account_id
            scope = "contact"
            scope_id = contact_id
        else:
            account_id = await _resolve_account_id(
                client=client,
                account_id=account_id,
                bearer_token=bearer_token,
            )
            scope = "account"
            scope_id = account_id
    except ActivityTimelineError:
        raise
    except Exception as exc:
        safe_error = redact_text(str(exc), max_chars=500)
        logger.error(f"Activity timeline scope resolution failed: error_type={type(exc).__name__} error={safe_error}")
        raise _activity_timeline_dependency_error(exc) from exc

    timeline: list[ActivityTimelineItem] = []
    domain_errors: dict[str, Exception] = {}

    fetch_coros: dict[str, Any] = {}
    if include_emails:
        fetch_coros["email"] = (
            _fetch_emails_for_contact(
                client=client,
                contact_email=contact_email,
                days=days,
                limit=limit,
                bearer_token=bearer_token,
            )
            if contact_email
            else _fetch_emails_for_account(
                client=client,
                account_id=account_id,
                days=days,
                limit=limit,
                bearer_token=bearer_token,
            )
        )
    if include_meetings and account_id:
        fetch_coros["meeting"] = (
            _fetch_meetings_for_contact(
                client=client,
                account_id=account_id,
                contact_email=contact_email,
                days=days,
                limit=limit,
                bearer_token=bearer_token,
            )
            if contact_email
            else _fetch_meetings_for_account(
                client=client,
                account_id=account_id,
                days=days,
                limit=limit,
                bearer_token=bearer_token,
            )
        )

    if fetch_coros:
        results = await asyncio.gather(*fetch_coros.values(), return_exceptions=True)
        for domain, result in zip(fetch_coros.keys(), results, strict=True):
            if isinstance(result, BaseException):
                if not isinstance(result, Exception):
                    raise result
                domain_errors[domain] = result
                safe_error = redact_text(str(result), max_chars=500)
                logger.error(f"Activity timeline {domain} query failed: {safe_error}")
            else:
                timeline.extend(result)

    if domain_errors:
        safe_domain_errors = {domain: redact_text(str(error), max_chars=500) for domain, error in domain_errors.items()}
        logger.warning(f"Activity timeline partial failure: {safe_domain_errors}")
        if not timeline:
            first_unavailable = next(
                (
                    error
                    for error in domain_errors.values()
                    if isinstance(error, ToolError) and is_graphql_service_unavailable_error(error)
                ),
                None,
            )
            raise _activity_timeline_dependency_error(first_unavailable or next(iter(domain_errors.values())))

    timeline.sort(key=_timeline_sort_key, reverse=True)
    return ActivityTimelineResult(
        items=timeline[offset : offset + limit],
        total=len(timeline),
        scope=scope,
        scope_id=scope_id,
        types=sorted(requested_types),
        days=days,
    )
