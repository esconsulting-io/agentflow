from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from typing import Any, Literal

from config.settings import MAIN_AGENT_NAME
from framework.base_client import depends_on_client
from framework.context.tool_context import get_user_id
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.utils.graphql_helper import execute_graphql, extract_graphql_payload
from tools.meetings.transcript_summary import extract_transcript_text
from tools.users.user_tools import fetch_users, match_users_by_name

GET_FIELD_MAPPINGS_QUERY = """
query GetFieldMappings($targetTableName: String!) {
  getFieldMappings(targetTableName: $targetTableName) {
    id
    name
    label
    type
    crmApiFieldName
    sourceFieldPath
    metadata
    readonly
  }
}
"""

logger = get_logger()

CalendarUpdateScope = Literal["INSTANCE", "SERIES"]
SendUpdates = Literal["all", "externalOnly", "none"]
ResponseStatus = Literal["needsAction", "declined", "tentative", "accepted"]
BotAction = Literal["schedule", "remove"]
SELF_REP_ID = "self"
GLOBAL_REP_ID = "all"


# ---------- Helpers ----------


def _current_user_id_for_calendar(*, tool_name: str) -> str:
    user_id = get_user_id()
    if not isinstance(user_id, str) or not user_id.strip():
        raise ToolError(
            "Current user context is required to scope calendar results.",
            tool_name=tool_name,
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    return user_id.strip()


def _normalize_calendar_rep_ids(rep_ids: list[str] | None, *, tool_name: str) -> list[str] | None:
    if rep_ids is None:
        return None
    if not isinstance(rep_ids, list):
        raise ToolError("repIds must be a list of strings", tool_name=tool_name)
    if not rep_ids:
        return None

    normalized: list[str] = []
    for rep_id in rep_ids:
        if not isinstance(rep_id, str):
            raise ToolError("repIds must be a list of strings", tool_name=tool_name)
        rep_id = rep_id.strip()
        if not rep_id:
            raise ToolError("repIds cannot contain empty strings", tool_name=tool_name)

        lowered = rep_id.lower()
        if lowered == GLOBAL_REP_ID:
            return []
        if lowered == SELF_REP_ID:
            rep_id = _current_user_id_for_calendar(tool_name=tool_name)

        if rep_id not in normalized:
            normalized.append(rep_id)

    return normalized


def _should_default_to_current_user_calendar(
    *,
    record_name: str | None,
    record_id: str | None,
    record_ids: list[str],
    attendee_email: str | None,
) -> bool:
    return not any(
        (
            record_name,
            record_id,
            record_ids,
            attendee_email,
        )
    )


def _format_meeting(meeting: dict) -> dict:
    """Flatten meeting data into a compact LLM-friendly dict, omitting null values.

    Handles both full meeting objects (from ``meeting(uuid)`` query) and
    lightweight search results (from ``searchSynclyMeetings``).
    """
    start_raw = meeting.get("startDateTime")
    end_raw = meeting.get("endDateTime")
    uuid = meeting.get("uuid") or meeting.get("meetingId")

    if not start_raw or not end_raw:
        result: dict[str, Any] = {"name": meeting.get("name", "Unknown")}
        if uuid:
            result["uuid"] = uuid
        return result

    start = datetime.fromisoformat(start_raw)
    end = datetime.fromisoformat(end_raw)
    duration = int((end - start).total_seconds() / 60)
    attendees = meeting.get("attendees") or []

    result: dict[str, Any] = {
        "uuid": uuid,
        "name": meeting.get("name", "Unknown"),
        "startDateTime": start_raw,
        "endDateTime": end_raw,
        "date": start.strftime("%Y-%m-%d"),
        "day": start.strftime("%A"),
        "time": start.strftime("%I:%M %p"),
        "duration_min": duration,
        "timezone": meeting.get("timezone", "UTC"),
        "is_recurring": meeting.get("isRecurring", False),
    }

    if attendees:
        result["attendees_count"] = len(attendees)
        result["internalOnly"] = all(a.get("isInternal") for a in attendees)
        result["attendees"] = [
            {
                k: v
                for k, v in {
                    "name": a.get("name"),
                    "email": a.get("email"),
                    "internal": a.get("isInternal"),
                }.items()
                if v is not None
            }
            for a in attendees[:8]
        ]

    if meeting.get("hasBotScheduled") is not None:
        result["has_bot_scheduled"] = meeting["hasBotScheduled"]
    if meeting.get("description"):
        result["description"] = meeting["description"]
    if meeting.get("meetingLink"):
        result["meeting_link"] = meeting["meetingLink"]

    # Account info: search results use "accounts", full objects no longer provide closestRecord.
    accounts = meeting.get("accounts")
    if isinstance(accounts, list) and accounts:
        result["account"] = accounts[0].get("accountName", "")

    return result


async def _fetch_meeting_detail(uuid: str) -> dict[str, Any] | None:
    """Fetch a single meeting's full details via ``meeting(uuid)``."""
    try:
        data = await execute_graphql(
            "MeetingDetail",
            MEETING_DETAIL_QUERY,
            {"uuid": uuid},
            tool_name="search_meetings",
        )
        return data.get("meeting") if isinstance(data, dict) else None
    except (RuntimeError, ValueError, KeyError):
        logger.debug(f"Failed to fetch meeting detail uuid={uuid}")
        return None


async def _fetch_meetings_by_uuid(
    uuids: list[str],
    *,
    return_raw: bool = False,
) -> list[dict[str, Any]] | dict[str, Any]:
    """Batch-fetch full meeting details in a single GraphQL call."""
    if not uuids:
        return [] if return_raw else {"count": 0, "meetings": []}
    try:
        data = await execute_graphql(
            "MeetingsByUuids",
            MEETINGS_BATCH_QUERY,
            {"uuids": uuids},
            tool_name="search_meetings",
        )
        meetings = (data.get("meetingsByUuids") or []) if isinstance(data, dict) else []
    except (RuntimeError, ValueError, KeyError):
        logger.debug("Batch meeting fetch failed, falling back to individual queries")
        results = await asyncio.gather(*(_fetch_meeting_detail(u) for u in uuids))
        meetings = [m for m in results if isinstance(m, dict)]
    if return_raw:
        return meetings
    formatted = [_format_meeting(m) for m in meetings]
    return {"count": len(formatted), "meetings": formatted}


def _apply_client_side_filters(
    meetings: list[dict[str, Any]],
    *,
    attendee_email: str | None = None,
    external_only: bool | None = None,
    internal_only: bool | None = None,
    response_status: str | None = None,
) -> list[dict[str, Any]]:
    """Filter full meeting dicts by attendee fields not available in the search index."""
    out: list[dict[str, Any]] = []
    for m in meetings:
        attendees = m.get("attendees") or []

        if attendee_email:
            emails = {(a.get("email") or "").lower() for a in attendees}
            if attendee_email.lower() not in emails:
                continue
        if external_only and (not attendees or all(a.get("isInternal") for a in attendees)):
            continue
        if internal_only and (not attendees or any(not a.get("isInternal") for a in attendees)):
            continue
        if response_status and not any(a.get("responseStatus") == response_status for a in attendees):
            continue

        out.append(m)
    return out


RESOLVE_ACCOUNT_QUERY = """
query SearchSynclyAccounts($input: SynclyAccountSearchInput!) {
  searchSynclyAccounts(input: $input) {
    data { accountId accountName }
  }
}
"""


async def _resolve_record_id(record_name: str) -> str:
    """Resolve a record name to its Syncly account ID via ES search."""
    data = await execute_graphql(
        "SearchSynclyAccounts",
        RESOLVE_ACCOUNT_QUERY,
        {"input": {"query": record_name, "limit": 1}},
        tool_name="_resolve_record",
    )
    accounts = ((data.get("searchSynclyAccounts") or {}).get("data") or []) if isinstance(data, dict) else []
    if not accounts:
        raise ToolError(
            f"No account found matching '{record_name}'.",
            tool_name="search_meetings",
        )
    account_id = accounts[0].get("accountId") if isinstance(accounts[0], dict) else None
    if not account_id:
        raise ToolError(
            f"Account matching '{record_name}' has no accountId.",
            tool_name="search_meetings",
        )
    return account_id


async def _get_meeting_purpose_field_mapping(*, tool_name: str) -> tuple[str, list[dict[str, Any]]]:
    """Load the meeting_purpose custom field mapping and normalized options."""
    data = await execute_graphql(
        "GetFieldMappings",
        GET_FIELD_MAPPINGS_QUERY,
        {"targetTableName": "meetings"},
        tool_name=tool_name,
    )
    mappings = data.get("getFieldMappings", []) if isinstance(data, dict) else []
    if not isinstance(mappings, list):
        raise ToolError("Expected getFieldMappings to return a list", tool_name=tool_name)

    purpose_field = next(
        (mapping for mapping in mappings if isinstance(mapping, dict) and mapping.get("name") == "meeting_purpose"),
        None,
    )
    if purpose_field is None:
        raise ToolError("`meeting_purpose` field mapping not found for meetings", tool_name=tool_name)

    field_id = purpose_field.get("id")
    if field_id is None:
        raise ToolError("`meeting_purpose` field mapping is missing id", tool_name=tool_name)

    metadata = purpose_field.get("metadata")
    options = metadata.get("options") if isinstance(metadata, dict) else []
    if not isinstance(options, list):
        options = []

    normalized_options: list[dict[str, Any]] = []
    for option in options:
        if not isinstance(option, dict):
            continue
        value = option.get("value")
        if value is None:
            continue
        normalized_options.append(
            {
                "value": str(value),
                "label": str(option.get("label") or value),
                "color": option.get("color"),
            }
        )

    return str(field_id), normalized_options


def _resolve_meeting_purpose_value(
    *,
    purpose_name: str | None,
    purpose_uuid: str | None,
    options: list[dict[str, Any]],
    tool_name: str,
) -> dict[str, Any]:
    """Resolve user-provided purposeName/purposeUuid to a concrete option value."""
    if purpose_uuid is not None:
        wanted = purpose_uuid.strip()
        if not wanted:
            raise ToolError("purposeUuid cannot be empty", tool_name=tool_name)

        if not options:
            return {"value": wanted, "label": wanted, "color": None}

        exact = next((opt for opt in options if opt["value"] == wanted), None)
        if exact:
            return exact

        available = [opt["value"] for opt in options]
        raise ToolError(
            f"Unknown purposeUuid '{wanted}'. Available values: {available}",
            tool_name=tool_name,
        )

    if purpose_name is None:
        raise ToolError("Provide purposeName or purposeUuid.", tool_name=tool_name)

    needle = purpose_name.strip().lower()
    if not needle:
        raise ToolError("purposeName cannot be empty", tool_name=tool_name)

    exact = next(
        (opt for opt in options if opt["label"].lower() == needle or opt["value"].lower() == needle),
        None,
    )
    if exact:
        return exact

    partial = next(
        (opt for opt in options if needle in opt["label"].lower() or needle in opt["value"].lower()),
        None,
    )
    if partial:
        return partial

    available = [opt["label"] for opt in options]
    raise ToolError(
        f"No purpose matching '{purpose_name}'. Available: {available}",
        tool_name=tool_name,
    )


# ---------- GraphQL Documents ----------


SEARCH_MEETINGS_QUERY = """
query SearchSynclyMeetings($input: SynclyMeetingSearchInput!) {
  searchSynclyMeetings(input: $input) {
    data {
      meetingId uuid name startDateTime endDateTime timezone
      source isRecurring isFullDay
      customFields
      accounts { accountId accountName }
    }
    pagination { total }
  }
}
"""

MEETING_DETAIL_QUERY = """
query MeetingDetail($uuid: ID!) {
  meeting(uuid: $uuid) {
    uuid name description startDateTime endDateTime timezone
    meetingLink isRecurring hasBotScheduled
    attendees { name email isInternal responseStatus }
  }
}
"""

MEETINGS_BATCH_QUERY = """
query MeetingsByUuids($uuids: [ID!]!) {
  meetingsByUuids(uuids: $uuids) {
    uuid sourceRecordId name description startDateTime endDateTime timezone
    meetingLink isRecurring hasBotScheduled
    attendees { name email isInternal responseStatus }
  }
}
"""

CREATE_MEETING_MUTATION = """
mutation NewMeeting($input: NewMeetingInput!) {
  newMeeting(input: $input) {
    meeting { uuid name meetingLink timezone startDateTime endDateTime isRecurring }
  }
}
"""

UPDATE_MEETING_MUTATION = """
mutation UpdateMeeting($input: UpdateMeetingCalendarInput!) {
  updateMeeting(input: $input) {
    success
    updatedEventId
    meeting { uuid name meetingLink timezone startDateTime endDateTime isRecurring }
    errors
  }
}
"""

DELETE_MEETING_MUTATION = """
mutation DeleteMeeting($input: DeleteMeetingCalendarInput!) {
  deleteMeeting(input: $input) {
    success
    deletedEventId
    deletedMeetingsCount
    errors
  }
}
"""

SCHEDULE_BOT_FOR_MEETING_MUTATION = """
mutation ScheduleBotForMeeting($input: ScheduleBotForMeetingInput!) {
  scheduleBotForMeeting(input: $input) {
    success
    botsCreated
    botIds
    errors
  }
}
"""

DELETE_BOT_FOR_MEETING_MUTATION = """
mutation DeleteBotForMeeting($input: DeleteBotForMeetingInput!) {
  deleteBotForMeeting(input: $input) {
    success
    botsDeleted
    errors
  }
}
"""

GET_MEETING_TRANSCRIPT_QUERY = """
query MeetingTranscript($uuid: ID!) {
  meeting(uuid: $uuid) {
    uuid
    transcripts {
      meetingId botId createdAt participantNames raw
    }
    attendees {
      name
      email
    }
  }
}
"""

SEARCH_TRANSCRIPTS_QUERY = """
query SearchTranscripts($input: SearchTranscriptsInput!) {
  searchTranscripts(input: $input) {
    results {
      meetingId
      meetingName
      botId
      timestamp
      snippet
      participantNames
    }
    total
  }
}
"""

AVAILABILITY_SEARCH_QUERY = """
query AvailabilitySearch($input: SynclyMeetingSearchInput!) {
  searchSynclyMeetings(input: $input) {
    data { startDateTime endDateTime }
  }
}
"""


UPSERT_FIELD_OBJECT_VALUE_MUTATION = """
mutation UpsertFieldObjectValue($input: UpsertFieldObjectValueInput!) {
  upsertFieldObjectValue(input: $input) {
    success
    crmWritebackSuccess
    esIndexSuccess
  }
}
"""

# ---------- Tools ----------


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="search_meetings",
    label="Search Meetings",
    description=(
        "Search meetings by date range, name, account, or attendee. "
        "Calendar-wide searches default to the current user's calendar; pass repIds=['all'] for global. "
        "Pass recordId (Syncly account ID) when available for fastest results. "
        "Falls back to recordName for name-based lookup. "
        "Returns meetings with attendees and account info."
    ),
    tags=["meetings", "search", "filter", "graphql"],
    group="Meetings",
    icon="magnifying_glass",
    source_type="meetings",
)
async def search_meetings(
    meetingUuids: list[str] | None = None,
    name: str | None = None,
    recordName: str | None = None,
    recordId: str | None = None,
    recordIds: list[str] | None = None,
    startDateTime: str | None = None,
    endDateTime: str | None = None,
    attendeeEmail: str | None = None,
    externalOnly: bool | None = None,
    internalOnly: bool | None = None,
    fullDay: bool | None = None,
    repIds: list[str] | None = None,
    responseStatus: ResponseStatus | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """
    Search meetings with flexible filters. Also accepts meetingUuids for direct lookup.

    Args:
        meetingUuids: Look up specific meetings by UUID. Bypasses date-range scoping.
        name: Filter by meeting name (contains match).
        recordName: Account name for name-based lookup (e.g. "Apple").
            Use recordId instead when the Syncly account ID is available.
        recordId: Syncly account ID (preferred over recordName). Provide recordId or recordIds, not both.
        recordIds: Syncly account IDs. Only one ID supported per call.
        startDateTime: Range start in ISO 8601. Omit both start/end to search all time.
        endDateTime: Range end in ISO 8601. Omit both start/end to search all time.
        attendeeEmail: Filter to meetings where this email is an attendee.
        externalOnly: Only meetings with external attendees. Cannot combine with internalOnly.
        internalOnly: Only internal-only meetings. Cannot combine with externalOnly.
        fullDay: true for full-day events only, false for timed events only.
        repIds: Filter to meetings where these reps are attendees. Pass ["self"] for the current user or ["all"]
            for the global meeting set. When omitted for calendar-wide searches, defaults to ["self"].
        responseStatus: Filter by the attendee's calendar response.
        limit: Max meetings to return.
    """
    if externalOnly and internalOnly:
        raise ToolError("externalOnly and internalOnly cannot both be true.")

    if isinstance(recordId, str):
        recordId = recordId.strip() or None

    normalized_record_ids = [
        candidate.strip() for candidate in (recordIds or []) if isinstance(candidate, str) and candidate.strip()
    ]

    if recordId is not None and normalized_record_ids:
        raise ToolError(
            "Provide either recordId or recordIds, not both.",
            tool_name="search_meetings",
        )

    if recordName and not recordId and not normalized_record_ids:
        recordId = await _resolve_record_id(recordName)

    # Direct UUID lookup → fetch full details via meeting(uuid)
    if meetingUuids:
        return await _fetch_meetings_by_uuid(meetingUuids)

    normalized_rep_ids = _normalize_calendar_rep_ids(repIds, tool_name="search_meetings")

    # Build searchSynclyMeetings input
    search_input: dict[str, Any] = {"limit": limit}

    if name is not None:
        search_input["query"] = name
    if recordId is not None:
        search_input["accountId"] = recordId
    elif normalized_record_ids:
        if len(normalized_record_ids) > 1:
            raise ToolError(
                "search_meetings currently supports a single account filter. "
                "Run one call per recordId when filtering multiple accounts.",
                tool_name="search_meetings",
            )
        search_input["accountId"] = normalized_record_ids[0]
    if normalized_rep_ids is not None:
        if normalized_rep_ids:
            search_input["attendeeUserIds"] = normalized_rep_ids
    elif _should_default_to_current_user_calendar(
        record_name=recordName,
        record_id=recordId,
        record_ids=normalized_record_ids,
        attendee_email=attendeeEmail,
    ):
        search_input["attendeeUserIds"] = [_current_user_id_for_calendar(tool_name="search_meetings")]

    es_filters: list[dict[str, Any]] = []
    if startDateTime is not None:
        es_filters.append({"range": {"startDateTime": {"gte": startDateTime}}})
    if endDateTime is not None:
        es_filters.append({"range": {"startDateTime": {"lte": endDateTime}}})
    if fullDay is not None:
        es_filters.append({"term": {"isFullDay": fullDay}})
    if es_filters:
        search_input["filters"] = es_filters

    search_input["sorting"] = {"field": "startDateTime", "order": "asc"}

    data = await execute_graphql(
        "SearchSynclyMeetings",
        SEARCH_MEETINGS_QUERY,
        {"input": search_input},
        tool_name="search_meetings",
    )
    payload = data.get("searchSynclyMeetings", {}) if isinstance(data, dict) else {}
    raw = payload.get("data") or []

    if not raw:
        return {"count": 0, "meetings": []}

    # Attendee-based filters require full meeting details (not in the search index).
    needs_detail = any(
        v is not None
        for v in (
            attendeeEmail,
            externalOnly,
            internalOnly,
            responseStatus,
        )
    )

    if needs_detail:
        accounts_by_uuid: dict[str, Any] = {}
        for meeting in raw:
            if not isinstance(meeting, dict):
                continue
            accounts = meeting.get("accounts")
            if not isinstance(accounts, list):
                continue
            for meeting_id in (
                meeting.get("uuid"),
                meeting.get("meetingId"),
                meeting.get("sourceRecordId"),
            ):
                if isinstance(meeting_id, str) and meeting_id:
                    accounts_by_uuid[meeting_id] = accounts

        uuids = [m.get("uuid") or m.get("meetingId") for m in raw]
        uuids = [u for u in uuids if u]
        detailed = await _fetch_meetings_by_uuid(uuids, return_raw=True)
        for meeting in detailed:
            if not isinstance(meeting, dict):
                continue
            existing_accounts = meeting.get("accounts")
            if isinstance(existing_accounts, list):
                continue
            for meeting_id in (
                meeting.get("uuid"),
                meeting.get("meetingId"),
                meeting.get("sourceRecordId"),
            ):
                if not isinstance(meeting_id, str) or not meeting_id:
                    continue
                cached_accounts = accounts_by_uuid.get(meeting_id)
                if isinstance(cached_accounts, list):
                    meeting["accounts"] = cached_accounts
                    break
        raw = _apply_client_side_filters(
            detailed,
            attendee_email=attendeeEmail,
            external_only=externalOnly,
            internal_only=internalOnly,
            response_status=responseStatus,
        )

    formatted = [_format_meeting(m) for m in raw]
    return {"count": len(formatted), "meetings": formatted}


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="check_availability",
    label="Check Availability",
    description=(
        "Check the user's calendar availability for a date range. "
        "Returns free time slots with durations. Use when the user asks "
        "about availability, free time, or when finding open slots to schedule."
    ),
    tags=["meetings", "calendar", "availability", "graphql"],
    group="Meetings",
    icon="calendar_days",
)
async def check_availability(
    startDateTime: str,
    endDateTime: str,
    minDurationMinutes: int = 30,
) -> dict[str, Any]:
    """
    Check calendar availability and return free time slots.

    Args:
        startDateTime: Range start in ISO 8601.
        endDateTime: Range end in ISO 8601.
        minDurationMinutes: Minimum slot duration in minutes.
    """
    search_input: dict[str, Any] = {
        "attendeeUserIds": [_current_user_id_for_calendar(tool_name="check_availability")],
        "filters": [
            {"range": {"startDateTime": {"lte": endDateTime}}},
            {"range": {"endDateTime": {"gte": startDateTime}}},
        ],
        "sorting": {"field": "startDateTime", "order": "asc"},
        "limit": 200,
    }
    data = await execute_graphql(
        "AvailabilitySearch",
        AVAILABILITY_SEARCH_QUERY,
        {"input": search_input},
        tool_name="check_availability",
    )
    payload = data.get("searchSynclyMeetings", {}) if isinstance(data, dict) else {}
    events = payload.get("data") or []

    range_start = datetime.fromisoformat(startDateTime)
    range_end = datetime.fromisoformat(endDateTime)

    intervals: list[tuple[datetime, datetime]] = []
    for event in events:
        event_start_raw = event.get("startDateTime")
        event_end_raw = event.get("endDateTime")
        if not isinstance(event_start_raw, str) or not isinstance(event_end_raw, str):
            continue
        try:
            event_start = datetime.fromisoformat(event_start_raw)
            event_end = datetime.fromisoformat(event_end_raw)
        except ValueError:
            continue
        if event_end <= range_start or event_start >= range_end:
            continue
        busy_start = max(event_start, range_start)
        busy_end = min(event_end, range_end)
        if busy_end <= busy_start:
            continue
        intervals.append((busy_start, busy_end))

    intervals.sort(key=lambda interval: interval[0])

    merged: list[tuple[datetime, datetime]] = []
    for start, end in intervals:
        if merged and start <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))

    min_delta = timedelta(minutes=minDurationMinutes)
    free_slots: list[dict[str, Any]] = []
    cursor = range_start

    for busy_start, busy_end in merged:
        if busy_start > cursor and (busy_start - cursor) >= min_delta:
            free_slots.append(
                {
                    "start": cursor.isoformat(),
                    "end": busy_start.isoformat(),
                    "duration_min": int((busy_start - cursor).total_seconds() / 60),
                }
            )
        cursor = max(cursor, busy_end)

    if cursor < range_end and (range_end - cursor) >= min_delta:
        free_slots.append(
            {
                "start": cursor.isoformat(),
                "end": range_end.isoformat(),
                "duration_min": int((range_end - cursor).total_seconds() / 60),
            }
        )

    return {
        "range": {"start": startDateTime, "end": endDateTime},
        "total_free_slots": len(free_slots),
        "total_free_minutes": sum(s["duration_min"] for s in free_slots),
        "free_slots": free_slots,
    }


@depends_on_client("graphql")
@tool(
    agent=MAIN_AGENT_NAME,
    name="create_meeting",
    label="Create Meeting",
    description=(
        "Create a meeting in the user's connected calendar. Auto-detects the calendar provider. "
        "Pass attendees as attendeeEmails. Auto-creates a video meeting link by default. "
        "Returns {meeting: {uuid, name, startDateTime, meetingLink, ...}}."
    ),
    tags=["meetings", "calendar", "create", "graphql"],
    group="Meetings",
    icon="calendar_days",
    require_approval=True,
)
async def create_meeting(
    name: str,
    startDateTime: str,
    endDateTime: str,
    timezone: str | None = None,
    description: str | None = None,
    meetingGoal: str | None = None,
    meetingLink: str | None = None,
    recurrence: dict[str, Any] | None = None,
    purposeUuid: str | None = None,
    attendeeEmails: list[str] | None = None,
    sendUpdates: SendUpdates | None = None,
    createMeetLink: bool = True,
    attachments: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Create a meeting in the user's connected calendar.

    Args:
        name: Meeting title.
        startDateTime: Start in ISO 8601.
        endDateTime: End in ISO 8601.
        timezone: IANA timezone (e.g. America/New_York).
        description: Meeting description/body.
        meetingGoal: Meeting goal text.
        meetingLink: Explicit meeting URL. Overrides auto-created meeting link.
        recurrence: Recurrence payload (e.g. {"freq": "WEEKLY", "interval": 1}).
        purposeUuid: Purpose UUID. Get available values from the meeting_purposes tool.
        attendeeEmails: Attendee email addresses. These users will receive calendar invitations.
        sendUpdates: Who receives email notifications about this event.
        createMeetLink: Auto-create a video meeting link for the event.
        attachments: List of ``{file_id, name}`` dicts. When provided, the
            corresponding files are attached to the calendar event (Google Drive
            links for Google Calendar; inline attachments for Outlook). Entries
            without a ``file_id`` are skipped.
    """
    input_payload: dict[str, Any] = {
        "name": name,
        "startDateTime": startDateTime,
        "endDateTime": endDateTime,
        "createMeetLink": createMeetLink,
        "source": "syncly",
        "isRecurring": recurrence is not None,
    }
    if timezone is not None:
        input_payload["timezone"] = timezone
    if description is not None:
        input_payload["description"] = description
    if meetingGoal is not None:
        input_payload["meetingGoal"] = meetingGoal
    if meetingLink is not None:
        input_payload["meetingLink"] = meetingLink
    if recurrence is not None:
        input_payload["recurrence"] = recurrence
    if purposeUuid is not None:
        input_payload["purposeUuid"] = purposeUuid
    if attendeeEmails is not None:
        input_payload["attendeeEmails"] = attendeeEmails
    if sendUpdates is not None:
        input_payload["sendUpdates"] = sendUpdates
    if attachments:
        mapped = [
            {"fileId": a["file_id"], "name": a.get("name")}
            for a in attachments
            if isinstance(a, dict) and a.get("file_id")
        ]
        if mapped:
            input_payload["attachments"] = mapped

    data = await execute_graphql(
        "NewMeeting",
        CREATE_MEETING_MUTATION,
        {"input": input_payload},
        tool_name="create_meeting",
    )
    result = extract_graphql_payload(data, "newMeeting", tool_name="create_meeting")
    meeting = result.get("meeting") if isinstance(result, dict) else None
    return {
        "meeting": _format_meeting(meeting) if meeting else None,
    }


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="update_meeting",
    label="Update Meeting",
    description=(
        "Update an existing calendar meeting (title, time, description, attendees). "
        "For recurring events, set scope to INSTANCE or SERIES. "
        "Use addAttendeeEmails/removeAttendeeEmails to modify attendees without replacing the full list. "
        "Returns {success, meeting: {uuid, name, ...}}."
    ),
    tags=["meetings", "calendar", "update", "graphql"],
    group="Meetings",
    icon="calendar_days",
    require_approval=True,
)
async def update_meeting(
    meetingUuid: str,
    scope: CalendarUpdateScope | None = None,
    sendUpdates: SendUpdates | None = None,
    name: str | None = None,
    description: str | None = None,
    timezone: str | None = None,
    startDateTime: str | None = None,
    endDateTime: str | None = None,
    attendeeEmails: list[str] | None = None,
    addAttendeeEmails: list[str] | None = None,
    removeAttendeeEmails: list[str] | None = None,
) -> dict[str, Any]:
    """
    Update a calendar meeting.

    Args:
        meetingUuid: UUID of the meeting to update.
        scope: For recurring events: update one instance or the whole series.
        sendUpdates: Email notification mode.
        name: New meeting title.
        description: New description.
        timezone: IANA timezone.
        startDateTime: New start in ISO 8601.
        endDateTime: New end in ISO 8601.
        attendeeEmails: Replace all attendees with this list. Prefer addAttendeeEmails/removeAttendeeEmails instead.
        addAttendeeEmails: Email addresses to add to the existing attendee list.
        removeAttendeeEmails: Email addresses to remove from the existing attendee list.
    """
    # Resolve add/remove into a full attendee list by fetching current attendees.
    resolved_attendees = attendeeEmails
    if addAttendeeEmails or removeAttendeeEmails:
        if attendeeEmails is not None:
            raise ToolError(
                "Cannot use attendeeEmails with addAttendeeEmails/removeAttendeeEmails. Use one or the other.",
                tool_name="update_meeting",
            )
        meeting_detail = await _fetch_meeting_detail(meetingUuid)
        if not meeting_detail:
            raise ToolError(f"Meeting {meetingUuid} not found", tool_name="update_meeting")

        current = {(a.get("email") or "").lower() for a in (meeting_detail.get("attendees") or []) if a.get("email")}
        if addAttendeeEmails:
            current |= {e.lower() for e in addAttendeeEmails}
        if removeAttendeeEmails:
            current -= {e.lower() for e in removeAttendeeEmails}
        resolved_attendees = sorted(current)

    input_payload: dict[str, Any] = {"meetingUuid": meetingUuid}
    if scope is not None:
        input_payload["scope"] = scope
    if sendUpdates is not None:
        input_payload["sendUpdates"] = sendUpdates
    if name is not None:
        input_payload["name"] = name
    if description is not None:
        input_payload["description"] = description
    if timezone is not None:
        input_payload["timezone"] = timezone
    if startDateTime is not None:
        input_payload["startDateTime"] = startDateTime
    if endDateTime is not None:
        input_payload["endDateTime"] = endDateTime
    if resolved_attendees is not None:
        input_payload["attendeeEmails"] = resolved_attendees

    data = await execute_graphql(
        "UpdateMeeting",
        UPDATE_MEETING_MUTATION,
        {"input": input_payload},
        tool_name="update_meeting",
    )
    result = extract_graphql_payload(data, "updateMeeting", tool_name="update_meeting")
    meeting = result.get("meeting") if isinstance(result, dict) else None
    return {
        "success": result.get("success", False),
        "meeting": _format_meeting(meeting) if meeting else None,
        **({"errors": result["errors"]} if result.get("errors") else {}),
    }


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="delete_meeting",
    label="Delete Meeting",
    description=(
        "Delete (cancel) a calendar meeting. For recurring events, set scope to INSTANCE or SERIES. Returns {success}."
    ),
    tags=["meetings", "calendar", "delete", "graphql"],
    group="Meetings",
    icon="calendar_days",
    require_approval=True,
)
async def delete_meeting(
    meetingUuid: str,
    scope: CalendarUpdateScope | None = None,
    sendUpdates: SendUpdates | None = None,
) -> dict[str, Any]:
    """
    Delete a calendar meeting.

    Args:
        meetingUuid: UUID of the meeting to delete.
        scope: For recurring events: delete one instance or the whole series.
        sendUpdates: Email notification mode.
    """
    input_payload: dict[str, Any] = {"meetingUuid": meetingUuid}
    if scope is not None:
        input_payload["scope"] = scope
    if sendUpdates is not None:
        input_payload["sendUpdates"] = sendUpdates

    data = await execute_graphql(
        "DeleteMeeting",
        DELETE_MEETING_MUTATION,
        {"input": input_payload},
        tool_name="delete_meeting",
    )
    result = extract_graphql_payload(data, "deleteMeeting", tool_name="delete_meeting")
    return {
        "success": result.get("success", False),
        "deletedCount": result.get("deletedMeetingsCount", 0),
        **({"errors": result["errors"]} if result.get("errors") else {}),
    }


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="get_transcript",
    label="Get Meeting Transcript",
    description=(
        "Get the full transcript text for a meeting. Returns readable text with speaker "
        "labels and participant names. Use get_transcript_summary instead when you need "
        "a concise overview with action items."
    ),
    tags=["meetings", "recall", "transcript", "graphql"],
    group="Meetings",
    icon="calendar_days",
)
async def get_transcript(meetingId: str) -> dict[str, Any]:
    """
    Get meeting transcript text with speaker labels.

    Args:
        meetingId: UUID of the meeting.
    """
    if not meetingId or not meetingId.strip():
        raise ToolError(
            "meetingId is required.",
            tool_name="get_transcript",
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    data = await execute_graphql(
        "MeetingTranscript",
        GET_MEETING_TRANSCRIPT_QUERY,
        {"uuid": meetingId.strip()},
        tool_name="get_transcript",
    )
    meeting = data.get("meeting") if isinstance(data, dict) else None
    if not meeting:
        raise ToolError(f"Meeting {meetingId} not found.", tool_name="get_transcript")
    transcripts = meeting.get("transcripts") or []
    if not transcripts:
        return {"meeting_id": meetingId, "text": "", "participants": []}
    text = extract_transcript_text(transcripts) or ""

    participant_names: list[str] = []
    for t in transcripts:
        for p in t.get("participantNames") or []:
            if p not in participant_names:
                participant_names.append(p)

    try:
        users = await fetch_users()
        resolved, _ = match_users_by_name(participant_names, users)
        resolved_map = {r["input"].lower(): r for r in resolved}
    except (ToolError, RuntimeError, ValueError, OSError):
        resolved_map = {}

    participants = []
    for name in participant_names:
        match = resolved_map.get(name.lower())
        if match:
            participants.append(
                {
                    "name": name,
                    "userId": match["userId"],
                    "email": match["email"],
                }
            )
        else:
            participants.append({"name": name})

    return {"meeting_id": meetingId, "text": text, "participants": participants}


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="manage_recording_bot",
    label="Manage Recording Bot",
    description=(
        "Schedule or remove a Recall recording bot for a meeting. "
        "action='schedule' to add a bot, action='remove' to cancel it."
    ),
    tags=["meetings", "recall", "bot", "graphql"],
    group="Meetings",
    icon="calendar_days",
    require_approval=True,
)
async def manage_recording_bot(
    meetingUuid: str,
    action: BotAction,
    forAllFutureInstances: bool = False,
) -> dict[str, Any]:
    """
    Schedule or remove a recording bot for a meeting.

    Args:
        meetingUuid: UUID of the meeting.
        action: 'schedule' to add a bot, 'remove' to cancel it.
        forAllFutureInstances: Apply to future recurring instances too (default: false).
    """
    if action == "schedule":
        return await execute_graphql(
            "ScheduleBotForMeeting",
            SCHEDULE_BOT_FOR_MEETING_MUTATION,
            {"input": {"meetingUuid": meetingUuid, "forAllFutureInstances": forAllFutureInstances}},
            tool_name="manage_recording_bot",
        )
    return await execute_graphql(
        "DeleteBotForMeeting",
        DELETE_BOT_FOR_MEETING_MUTATION,
        {"input": {"meetingUuid": meetingUuid, "forAllFutureInstances": forAllFutureInstances}},
        tool_name="manage_recording_bot",
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="meeting_purposes",
    label="List Meeting Purposes",
    description=(
        "List all meeting purpose options from the meeting_purpose custom field. "
        "Returns {count, purposes: [{uuid, name, color}]}."
    ),
    tags=["meetings", "purpose", "lookup", "graphql"],
    group="Meetings",
    icon="calendar_days",
)
async def meeting_purposes() -> dict[str, Any]:
    """List available meeting purposes for the current tenant."""
    _, options = await _get_meeting_purpose_field_mapping(tool_name="meeting_purposes")
    purposes = [
        {
            "uuid": opt["value"],
            "name": opt["label"],
            "color": opt.get("color"),
            "keywords": [],
        }
        for opt in options
    ]
    return {"count": len(purposes), "purposes": purposes}


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="edit_meeting_purpose",
    label="Edit Meeting Purpose",
    description=("Change a meeting's purpose/category. Accepts purposeName (e.g. 'Demo') or purposeUuid directly."),
    tags=["meetings", "purpose", "graphql"],
    group="Meetings",
    icon="calendar_days",
    require_approval=True,
)
async def edit_meeting_purpose(
    uuid: str,
    purposeName: str | None = None,
    purposeUuid: str | None = None,
) -> dict[str, Any]:
    """
    Change the purpose of a meeting.

    Args:
        uuid: Meeting UUID.
        purposeName: Purpose name (e.g. "Demo"). Resolved automatically. Provide purposeName or purposeUuid.
        purposeUuid: Purpose UUID. Provide purposeName or purposeUuid.
    """
    meeting_uuid = uuid.strip() if isinstance(uuid, str) else ""
    if not meeting_uuid:
        raise ToolError("uuid is required", tool_name="edit_meeting_purpose")

    field_uuid, options = await _get_meeting_purpose_field_mapping(tool_name="edit_meeting_purpose")
    purpose = _resolve_meeting_purpose_value(
        purpose_name=purposeName,
        purpose_uuid=purposeUuid,
        options=options,
        tool_name="edit_meeting_purpose",
    )

    data = await execute_graphql(
        "UpsertFieldObjectValue",
        UPSERT_FIELD_OBJECT_VALUE_MUTATION,
        {
            "input": {
                "fieldUuid": field_uuid,
                "objectType": "meetings",
                "objectUuid": meeting_uuid,
                "value": purpose["value"],
            }
        },
        tool_name="edit_meeting_purpose",
    )
    payload = data.get("upsertFieldObjectValue", {}) if isinstance(data, dict) else {}
    if not isinstance(payload, dict) or not payload.get("success"):
        raise ToolError(
            "Failed to set meeting purpose via upsertFieldObjectValue",
            tool_name="edit_meeting_purpose",
        )

    return {
        "success": True,
        "meeting": {
            "uuid": meeting_uuid,
            "purpose": {
                "uuid": purpose["value"],
                "name": purpose["label"],
                "color": purpose.get("color"),
            },
        },
        "writeback": {
            "crm": payload.get("crmWritebackSuccess"),
            "es": payload.get("esIndexSuccess"),
        },
    }


# ---------- Meeting Note Query ----------

GET_MEETING_NOTE_QUERY = """
query GetMeetingNote($uuid: ID!) {
  meeting(uuid: $uuid) {
    uuid
    name
    note {
      uuid
      name
      body
      createdBy { userId firstName lastName email }
      updatedBy { userId firstName lastName email }
      createdAt
      updatedAt
    }
  }
}
"""


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="get_meeting_note",
    label="Get Meeting Note",
    description=(
        "Get the note for a meeting. Returns the note body and metadata, or indicates no note exists for the meeting."
    ),
    tags=["meetings", "notes", "graphql"],
    group="Meetings",
    icon="calendar_days",
)
async def get_meeting_note(meetingUuid: str) -> dict[str, Any]:
    """
    Get the note attached to a meeting.

    Args:
        meetingUuid: UUID of the meeting to get the note for.
    """
    if not meetingUuid or not meetingUuid.strip():
        raise ToolError(
            "meetingUuid is required.",
            tool_name="get_meeting_note",
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    data = await execute_graphql(
        "GetMeetingNote",
        GET_MEETING_NOTE_QUERY,
        {"uuid": meetingUuid.strip()},
        tool_name="get_meeting_note",
    )
    meeting = data.get("meeting") if isinstance(data, dict) else None
    if not isinstance(meeting, dict):
        raise ToolError(
            f"Meeting not found: {meetingUuid}",
            tool_name="get_meeting_note",
            is_retryable=False,
            error_type="NOT_FOUND",
        )

    note = meeting.get("note")
    if not note:
        return {
            "meeting_uuid": meeting["uuid"],
            "meeting_name": meeting.get("name"),
            "has_note": False,
        }

    return {
        "meeting_uuid": meeting["uuid"],
        "meeting_name": meeting.get("name"),
        "has_note": True,
        "note": {
            "uuid": note["uuid"],
            "name": note.get("name"),
            "body": note.get("body"),
            "created_by": note.get("createdBy"),
            "updated_by": note.get("updatedBy"),
            "created_at": note.get("createdAt"),
            "updated_at": note.get("updatedAt"),
        },
    }


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="get_transcript_summary",
    label="Get Transcript Summary",
    description=(
        "Get an LLM-generated summary of a meeting's transcript with action items and risks. "
        "Generates and caches the summary on first call; subsequent calls return the cached "
        "version instantly. Set force=true to regenerate from the transcript. "
        "Returns a reason field when the summary cannot be produced: meeting_not_found, "
        "no_transcript (no recording bot), transcript_pending (still processing), "
        "or generation_failed."
    ),
    tags=["meetings", "transcript", "summary", "graphql"],
    group="Meetings",
    icon="calendar_days",
    source_type="meetings",
)
async def get_transcript_summary(meetingId: str, force: bool = False) -> dict[str, Any]:
    """
    Get a structured summary of a meeting transcript.

    Returns summary text, action items (with owners), and risks/blockers.
    Generates the summary on first call and persists it on the meeting for reuse.

    Args:
        meetingId: UUID of the meeting to summarize.
        force: Regenerate the summary from the transcript even if a cached summary exists.
    """
    if not meetingId or not meetingId.strip():
        raise ToolError(
            "meetingId is required.",
            tool_name="get_transcript_summary",
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    from tools.meetings.transcript_summary import (
        NoTranscriptError,
        TranscriptNotFoundError,
        TranscriptPendingError,
        TranscriptSummaryExecutionError,
        TranscriptSummaryValidationError,
        summarize_transcript,
    )

    normalized_meeting_id = meetingId.strip()
    try:
        result = await summarize_transcript(normalized_meeting_id, force=force)
    except TranscriptNotFoundError:
        return {
            "meeting_id": normalized_meeting_id,
            "has_transcript": False,
            "reason": "meeting_not_found",
            "summary": None,
            "action_items": [],
            "risks": [],
        }
    except NoTranscriptError:
        return {
            "meeting_id": normalized_meeting_id,
            "has_transcript": False,
            "reason": "no_transcript",
            "summary": None,
            "action_items": [],
            "risks": [],
        }
    except TranscriptPendingError:
        return {
            "meeting_id": normalized_meeting_id,
            "has_transcript": False,
            "reason": "transcript_pending",
            "summary": None,
            "action_items": [],
            "risks": [],
        }
    except (TranscriptSummaryValidationError, TranscriptSummaryExecutionError) as exc:
        logger.warning(f"Transcript summary generation failed for meeting {normalized_meeting_id}: {exc}")
        return {
            "meeting_id": normalized_meeting_id,
            "has_transcript": True,
            "reason": "generation_failed",
            "summary": None,
            "action_items": [],
            "risks": [],
        }
    return result


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="search_transcripts",
    label="Search Transcripts",
    description=(
        "Search meeting transcripts by keyword. Returns matching snippets with meeting info. "
        "Use this to find what was discussed in past meetings (e.g. 'what did they say about pricing')."
    ),
    tags=["meetings", "transcripts", "search", "graphql"],
    group="Meetings",
    icon="calendar_days",
    source_type="meetings",
)
async def search_transcripts(
    query: str,
    limit: int = 10,
    days: int = 90,
) -> dict[str, Any]:
    """
    Search meeting transcript text by keyword.

    Args:
        query: Keywords to search for in transcript text.
        limit: Max results to return (default 10).
        days: Only search transcripts from the last N days (default 90).
    """
    if not query or not query.strip():
        raise ToolError("query is required", tool_name="search_transcripts")

    variables = {
        "input": {
            "query": query.strip(),
            "limit": min(limit, 50),
            "days": days,
        }
    }

    data = await execute_graphql(
        "SearchTranscripts",
        SEARCH_TRANSCRIPTS_QUERY,
        variables,
        tool_name="search_transcripts",
    )
    payload = extract_graphql_payload(data, "searchTranscripts", tool_name="search_transcripts")
    results = payload.get("results", [])

    return {
        "results": [
            {
                "meeting_id": r.get("meetingId"),
                "meeting_name": r.get("meetingName"),
                "timestamp": r.get("timestamp"),
                "snippet": r.get("snippet"),
                "participants": r.get("participantNames", []),
            }
            for r in results
            if isinstance(r, dict)
        ],
        "total": payload.get("total", 0),
    }
