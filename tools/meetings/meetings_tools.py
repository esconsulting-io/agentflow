from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any, Literal

from framework.exceptions import ToolError
from framework.base_client import depends_on_client
from framework.decorators import tool
from framework.logging.enhanced_logger import get_logger
from tools.internal.graphql_helper import execute_graphql

logger = get_logger()

CalendarUpdateScope = Literal["INSTANCE", "SERIES"]
SendUpdates = Literal["all", "externalOnly", "none"]
ResponseStatus = Literal["needsAction", "declined", "tentative", "accepted"]
RecordType = Literal["Account", "Opportunity", "Lead", "Contact"]
BotAction = Literal["schedule", "remove"]


# ---------- Helpers ----------


def _format_meeting(meeting: dict) -> dict:
    """Flatten meeting data into a compact LLM-friendly dict, omitting null values."""
    start = datetime.fromisoformat(meeting["startDateTime"].replace("Z", "+00:00"))
    end = datetime.fromisoformat(meeting["endDateTime"].replace("Z", "+00:00"))
    duration = int((end - start).total_seconds() / 60)

    attendees = meeting.get("attendees", [])

    result = {
        "uuid": meeting["uuid"],
        "name": meeting["name"],
        "startDateTime": meeting.get("startDateTime"),
        "endDateTime": meeting.get("endDateTime"),
        "date": start.strftime("%Y-%m-%d"),
        "day": start.strftime("%A"),
        "time": start.strftime("%I:%M %p"),
        "duration_min": duration,
        "timezone": meeting.get("timezone", "UTC"),
        "attendees_count": len(attendees),
        "internalOnly": all(a.get("isInternal") for a in attendees) if attendees else True,
        "is_recurring": meeting.get("isRecurring", False),
        "has_bot_scheduled": meeting.get("hasBotScheduled", False),
    }

    if meeting.get("description"):
        result["description"] = meeting["description"]
    if meeting.get("meetingLink"):
        result["meeting_link"] = meeting["meetingLink"]
    if meeting.get("purpose"):
        result["purpose"] = meeting["purpose"]["name"]
    if meeting.get("closestRecord"):
        result["account"] = meeting["closestRecord"]["name"]
        result["account_type"] = meeting["closestRecord"]["type"]
    if attendees:
        result["attendees"] = [
            {k: v for k, v in {
                "name": a.get("name"),
                "email": a.get("email"),
                "internal": a.get("isInternal"),
            }.items() if v is not None}
            for a in attendees[:8]
        ]

    return result


async def _resolve_purpose_uuids(purpose_name: str) -> list[str]:
    """Resolve a purpose name to UUID(s) via GQL. Case-insensitive."""
    data = await execute_graphql("Purposes", PURPOSES_QUERY, tool_name="_resolve_purpose")
    purposes = data.get("purposes", []) if isinstance(data, dict) else []
    name_lower = purpose_name.lower()
    matched = [p["uuid"] for p in purposes if p.get("name", "").lower() == name_lower]
    if not matched:
        matched = [p["uuid"] for p in purposes if name_lower in p.get("name", "").lower()]
    if not matched:
        available = [p.get("name") for p in purposes]
        raise ToolError(
            f"No purpose matching '{purpose_name}'. Available: {available}",
            tool_name="search_meetings",
        )
    return matched


async def _resolve_record_id(record_name: str) -> str:
    """Resolve a record name to its integration record ID via GQL."""
    data = await execute_graphql(
        "SearchIntegrationRecords",
        SEARCH_INTEGRATION_RECORDS_QUERY,
        {"input": {"query": record_name}},
        tool_name="_resolve_record",
    )
    records = data.get("searchIntegrationRecords", []) if isinstance(data, dict) else []
    if not records:
        raise ToolError(
            f"No CRM record found matching '{record_name}'.",
            tool_name="search_meetings",
        )
    return records[0]["id"]


# ---------- GraphQL Documents ----------


MEETINGS_QUERY = """
query Meetings($query: MeetingsQueryInput) {
  meetings(query: $query) {
    uuid name description startDateTime endDateTime timezone
    meetingLink isRecurring hasBotScheduled
    purpose { uuid name }
    closestRecord { id name type }
    attendees { name email isInternal }
  }
}
"""

CALENDAR_SEARCH_QUERY = """
query CalendarSearch($query: CalendarSearchInput) {
  calendarSearch(query: $query) {
    uuid name description startDateTime endDateTime timezone
    meetingLink isRecurring hasBotScheduled
    purpose { uuid name }
    closestRecord { id name type }
    attendees { name email isInternal }
  }
}
"""

CREATE_MEETING_IN_GOOGLE_CALENDAR_MUTATION = """
mutation CreateMeetingInGoogleCalendar($input: CreateMeetingInGoogleCalendarInput!) {
  createMeetingInGoogleCalendar(input: $input) {
    success
    eventId
    meeting { uuid name meetingLink timezone startDateTime endDateTime isRecurring }
    errors
  }
}
"""

UPDATE_MEETING_IN_GOOGLE_CALENDAR_MUTATION = """
mutation UpdateMeetingInGoogleCalendar($input: UpdateMeetingInGoogleCalendarInput!) {
  updateMeetingInGoogleCalendar(input: $input) {
    success
    updatedEventId
    meeting { uuid name meetingLink timezone startDateTime endDateTime isRecurring }
    errors
  }
}
"""

DELETE_MEETING_IN_GOOGLE_CALENDAR_MUTATION = """
mutation DeleteMeetingInGoogleCalendar($input: DeleteMeetingInGoogleCalendarInput!) {
  deleteMeetingInGoogleCalendar(input: $input) {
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

GET_TRANSCRIPTS_QUERY = """
query GetTranscripts($input: GetTranscriptsInput!) {
  getTranscripts(input: $input) {
    transcripts {
      meetingId botId title createdAt
      durationSeconds participantNames
    }
  }
}
"""

GET_TRANSCRIPT_WITH_TEXT_QUERY = """
query GetTranscriptWithText($input: GetTranscriptInput!) {
  getTranscript(input: $input) {
    transcript {
      meetingId botId createdAt participantNames text
    }
  }
}
"""

AVAILABILITY_QUERY = """
query CalendarSearch($query: CalendarSearchInput) {
  calendarSearch(query: $query) {
    startDateTime endDateTime
  }
}
"""

PURPOSES_QUERY = """
query Purposes {
  purposes { uuid name color keywords }
}
"""

SEARCH_INTEGRATION_RECORDS_QUERY = """
query SearchIntegrationRecords($input: SearchIntegrationRecordsInput!) {
  searchIntegrationRecords(input: $input) { id name type }
}
"""

LINK_MEETING_TO_RECORD_MUTATION = """
mutation LinkMeetingToRecord($input: LinkMeetingToRecordInput!) {
  linkMeetingToRecord(input: $input) {
    meeting {
      uuid name
      closestRecord { id name type }
    }
  }
}
"""

UNLINK_MEETING_TO_RECORD_MUTATION = """
mutation UnlinkMeetingToRecord($input: UnlinkMeetingToRecordInput!) {
  unlinkMeetingToRecord(input: $input) {
    meeting { uuid name closestRecord }
  }
}
"""

EDIT_MEETING_PURPOSE_MUTATION = """
mutation EditMeetingPurpose($input: EditMeetingPurposeInput!) {
  editMeetingPurpose(input: $input) {
    meeting {
      uuid name
      purpose { uuid name }
    }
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
        "Search meetings by date range, name, purpose, account, or attendee. "
        "Accepts purposeName (e.g. 'Demo') or recordName (e.g. 'Apple') directly — "
        "no need to look up UUIDs first. Returns meetings with attendees, purpose, "
        "and account info — enough to answer most questions directly."
    ),
    tags=["meetings", "search", "filter", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
    source_type="meetings",
)
async def search_meetings(
    meetingUuids: list[str] | None = None,
    name: str | None = None,
    purposeName: str | None = None,
    purposeUuid: str | None = None,
    purposeUuids: list[str] | None = None,
    recordName: str | None = None,
    recordId: str | None = None,
    recordIds: list[str] | None = None,
    startDateTime: str | None = None,
    endDateTime: str | None = None,
    attendeeEmail: str | None = None,
    externalOnly: bool | None = None,
    internalOnly: bool | None = None,
    rating: int | None = None,
    fullDay: bool | None = None,
    repIds: list[str] | None = None,
    responseStatus: ResponseStatus | None = None,
    limit: int = 25,
) -> dict[str, Any]:
    """
    Search meetings with flexible filters. Also accepts meetingUuids for direct lookup.

    Args:
        meetingUuids: Look up specific meetings by UUID (bypasses date-range scoping).
        name: Filter by meeting name (contains match).
        purposeName: Filter by purpose name (e.g. 'Demo'). Resolved automatically.
        purposeUuid: Filter by single purpose UUID.
        purposeUuids: Filter by multiple purpose UUIDs.
        recordName: Filter by CRM account/record name (e.g. 'Apple'). Resolved automatically.
        recordId: Filter by single CRM record UUID.
        recordIds: Filter by multiple CRM record UUIDs.
        startDateTime: Range start in ISO 8601.
        endDateTime: Range end in ISO 8601.
        attendeeEmail: Filter by attendee email.
        externalOnly: Only meetings with external attendees.
        internalOnly: Only internal-only meetings.
        rating: Filter by meeting rating.
        fullDay: True for full-day only, false for timed only.
        repIds: Filter by rep IDs.
        responseStatus: Filter by attendee response (needsAction, declined, tentative, accepted).
        limit: Max meetings to return (default: 25).
    """
    if externalOnly and internalOnly:
        raise ToolError("externalOnly and internalOnly cannot both be true.")

    if purposeName and not purposeUuid and not purposeUuids:
        purposeUuids = await _resolve_purpose_uuids(purposeName)

    if recordName and not recordId and not recordIds:
        recordId = await _resolve_record_id(recordName)

    # Route to calendar search when only date-range + simple filters are used
    # (UUID lookups always go through the meetings resolver)
    meetings_only_params = (meetingUuids, name, rating, attendeeEmail, recordId, recordIds, responseStatus)
    use_calendar = (
        startDateTime is not None
        and endDateTime is not None
        and not any(p is not None for p in meetings_only_params)
    )

    if use_calendar:
        query_payload: dict[str, Any] = {
            "startDateTime": startDateTime,
            "endDateTime": endDateTime,
            "fullDay": fullDay or False,
            "externalOnly": externalOnly or False,
            "internalOnly": internalOnly or False,
            "isLinked": True,
            "limit": limit,
        }
        if purposeUuids is not None:
            query_payload["purposeUuids"] = purposeUuids
        if repIds is not None:
            query_payload["repIds"] = repIds

        data = await execute_graphql(
            "CalendarSearch", CALENDAR_SEARCH_QUERY,
            {"query": query_payload}, tool_name="search_meetings",
        )
        raw = data.get("calendarSearch", [])
    else:
        query_payload: dict[str, Any] = {"limit": limit}
        if meetingUuids is not None:
            query_payload["uuids"] = meetingUuids
        if name is not None:
            query_payload["name"] = name
        if purposeUuid is not None:
            query_payload["purposeUuid"] = purposeUuid
        if purposeUuids is not None:
            query_payload["purposeUuids"] = purposeUuids
        if rating is not None:
            query_payload["rating"] = rating
        if fullDay is not None:
            query_payload["fullDay"] = fullDay
        if externalOnly is not None:
            query_payload["externalOnly"] = externalOnly
        if internalOnly is not None:
            query_payload["internalOnly"] = internalOnly
        if startDateTime is not None:
            query_payload["startDateTime"] = startDateTime
        if endDateTime is not None:
            query_payload["endDateTime"] = endDateTime
        if attendeeEmail is not None:
            query_payload["attendeeEmail"] = attendeeEmail
        if recordId is not None:
            query_payload["recordId"] = recordId
        if recordIds is not None:
            query_payload["recordIds"] = recordIds
        if repIds is not None:
            query_payload["repIds"] = repIds
        if responseStatus is not None:
            query_payload["responseStatus"] = responseStatus

        data = await execute_graphql(
            "Meetings", MEETINGS_QUERY,
            {"query": query_payload}, tool_name="search_meetings",
        )
        raw = data.get("meetings", [])

    if not raw:
        return {"count": 0, "meetings": []}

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
    icon="google_calendar",
    icon_type="custom",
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
        minDurationMinutes: Minimum slot duration in minutes (default: 30).
    """
    data = await execute_graphql(
        "CalendarSearch", AVAILABILITY_QUERY,
        {"query": {"startDateTime": startDateTime, "endDateTime": endDateTime}},
        tool_name="check_availability",
    )
    events = data.get("calendarSearch", [])

    range_start = datetime.fromisoformat(startDateTime.replace("Z", "+00:00"))
    range_end = datetime.fromisoformat(endDateTime.replace("Z", "+00:00"))

    intervals = sorted(
        [
            (
                datetime.fromisoformat(e["startDateTime"].replace("Z", "+00:00")),
                datetime.fromisoformat(e["endDateTime"].replace("Z", "+00:00")),
            )
            for e in events
        ],
        key=lambda x: x[0],
    )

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
            free_slots.append({
                "start": cursor.isoformat(),
                "end": busy_start.isoformat(),
                "duration_min": int((busy_start - cursor).total_seconds() / 60),
            })
        cursor = max(cursor, busy_end)

    if cursor < range_end and (range_end - cursor) >= min_delta:
        free_slots.append({
            "start": cursor.isoformat(),
            "end": range_end.isoformat(),
            "duration_min": int((range_end - cursor).total_seconds() / 60),
        })

    return {
        "range": {"start": startDateTime, "end": endDateTime},
        "total_free_slots": len(free_slots),
        "total_free_minutes": sum(s["duration_min"] for s in free_slots),
        "free_slots": free_slots,
    }


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="meeting_purposes",
    label="List Meeting Purposes",
    description=(
        "List all meeting purpose types in the workspace. "
        "Not needed before search_meetings (it resolves purpose names automatically)."
    ),
    tags=["meetings", "purpose", "lookup", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def meeting_purposes() -> dict[str, Any]:
    """List available meeting purposes for the current tenant."""
    data = await execute_graphql("Purposes", PURPOSES_QUERY, tool_name="meeting_purposes")
    purposes = data.get("purposes", []) if isinstance(data, dict) else []
    return {"count": len(purposes), "purposes": purposes}


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="create_meeting",
    label="Create Meeting",
    description=(
        "Create a meeting in the user's Google Calendar. "
        "Pass attendees as attendeeEmails. Auto-creates a Meet link by default."
    ),
    tags=["meetings", "calendar", "create", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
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
) -> dict[str, Any]:
    """
    Create a meeting in Google Calendar.

    Args:
        name: Meeting title.
        startDateTime: Start in ISO 8601.
        endDateTime: End in ISO 8601.
        timezone: IANA timezone (e.g. America/New_York).
        description: Meeting description/body.
        meetingGoal: Meeting goal text.
        meetingLink: Explicit meeting URL (overrides auto-created Meet link).
        recurrence: Google-style recurrence payload.
        purposeUuid: Purpose UUID from meeting_purposes.
        attendeeEmails: Attendee email list.
        sendUpdates: Email notification mode (all, externalOnly, none).
        createMeetLink: Auto-create a Meet link (default: true).
    """
    meeting_payload: dict[str, Any] = {
        "name": name,
        "startDateTime": startDateTime,
        "endDateTime": endDateTime,
    }
    if timezone is not None:
        meeting_payload["timezone"] = timezone
    if description is not None:
        meeting_payload["description"] = description
    if meetingGoal is not None:
        meeting_payload["meetingGoal"] = meetingGoal
    if meetingLink is not None:
        meeting_payload["meetingLink"] = meetingLink
    if recurrence is not None:
        meeting_payload["recurrence"] = recurrence
    if purposeUuid is not None:
        meeting_payload["purposeUuid"] = purposeUuid

    input_payload: dict[str, Any] = {
        "createMeetLink": createMeetLink,
        "overwriteExisting": False,
        "meeting": meeting_payload,
    }
    if attendeeEmails is not None:
        input_payload["attendeeEmails"] = attendeeEmails
    if sendUpdates is not None:
        input_payload["sendUpdates"] = sendUpdates

    data = await execute_graphql(
        "CreateMeetingInGoogleCalendar", CREATE_MEETING_IN_GOOGLE_CALENDAR_MUTATION,
        {"input": input_payload}, tool_name="create_meeting",
    )
    result = data.get("createMeetingInGoogleCalendar", data)
    meeting = result.get("meeting") if isinstance(result, dict) else None
    return {
        "success": result.get("success", False),
        "meeting": _format_meeting(meeting) if meeting else None,
        **({"errors": result["errors"]} if result.get("errors") else {}),
    }


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="update_meeting",
    label="Update Meeting",
    description=(
        "Update an existing calendar meeting (title, time, description, attendees). "
        "For recurring events, set scope to INSTANCE or SERIES."
    ),
    tags=["meetings", "calendar", "update", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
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
) -> dict[str, Any]:
    """
    Update a calendar meeting.

    Args:
        meetingUuid: UUID of the meeting to update.
        scope: For recurring events: INSTANCE (one) or SERIES (all).
        sendUpdates: Email notification mode (all, externalOnly, none).
        name: New meeting title.
        description: New description.
        timezone: IANA timezone.
        startDateTime: New start in ISO 8601.
        endDateTime: New end in ISO 8601.
        attendeeEmails: Replacement attendee email list.
    """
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
    if attendeeEmails is not None:
        input_payload["attendeeEmails"] = attendeeEmails

    data = await execute_graphql(
        "UpdateMeetingInGoogleCalendar", UPDATE_MEETING_IN_GOOGLE_CALENDAR_MUTATION,
        {"input": input_payload}, tool_name="update_meeting",
    )
    result = data.get("updateMeetingInGoogleCalendar", data)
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
        "Delete (cancel) a calendar meeting. "
        "For recurring events, set scope to INSTANCE or SERIES."
    ),
    tags=["meetings", "calendar", "delete", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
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
        scope: For recurring events: INSTANCE (one) or SERIES (all).
        sendUpdates: Email notification mode (all, externalOnly, none).
    """
    input_payload: dict[str, Any] = {"meetingUuid": meetingUuid}
    if scope is not None:
        input_payload["scope"] = scope
    if sendUpdates is not None:
        input_payload["sendUpdates"] = sendUpdates

    data = await execute_graphql(
        "DeleteMeetingInGoogleCalendar", DELETE_MEETING_IN_GOOGLE_CALENDAR_MUTATION,
        {"input": input_payload}, tool_name="delete_meeting",
    )
    result = data.get("deleteMeetingInGoogleCalendar", data)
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
        "Get transcript for a meeting. Pass meetingId to auto-fetch the transcript with text. "
        "Pass botId for a specific recording. Returns transcript text for summarization."
    ),
    tags=["meetings", "recall", "transcript", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def get_transcript(
    meetingId: str | None = None,
    accountId: str | None = None,
    botId: str | None = None,
) -> dict[str, Any]:
    """
    Get meeting transcript(s). Auto-fetches full text when a single transcript is found.

    Args:
        meetingId: Meeting UUID to find transcripts for.
        accountId: Account UUID to find transcripts for.
        botId: Specific Recall bot ID to get transcript text directly.
    """
    if botId:
        return await execute_graphql(
            "GetTranscriptWithText", GET_TRANSCRIPT_WITH_TEXT_QUERY,
            {"input": {"botId": botId}}, tool_name="get_transcript",
        )

    if not meetingId and not accountId:
        raise ToolError(
            "Provide meetingId, accountId, or botId.",
            tool_name="get_transcript",
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    input_payload: dict[str, Any] = {}
    if meetingId:
        input_payload["meetingId"] = meetingId
    if accountId:
        input_payload["accountId"] = accountId

    data = await execute_graphql(
        "GetTranscripts", GET_TRANSCRIPTS_QUERY,
        {"input": input_payload}, tool_name="get_transcript",
    )
    transcripts = (data.get("getTranscripts") or {}).get("transcripts", [])

    if len(transcripts) == 1 and transcripts[0].get("botId"):
        text_data = await execute_graphql(
            "GetTranscriptWithText", GET_TRANSCRIPT_WITH_TEXT_QUERY,
            {"input": {"botId": transcripts[0]["botId"]}}, tool_name="get_transcript",
        )
        return text_data

    return {"transcripts": transcripts, "count": len(transcripts)}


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
    icon="google_calendar",
    icon_type="custom",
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
            "ScheduleBotForMeeting", SCHEDULE_BOT_FOR_MEETING_MUTATION,
            {"input": {"meetingUuid": meetingUuid, "forAllFutureInstances": forAllFutureInstances}},
            tool_name="manage_recording_bot",
        )
    return await execute_graphql(
        "DeleteBotForMeeting", DELETE_BOT_FOR_MEETING_MUTATION,
        {"input": {"meetingUuid": meetingUuid, "forAllFutureInstances": forAllFutureInstances}},
        tool_name="manage_recording_bot",
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="link_meeting_to_record",
    label="Link Meeting to Record",
    description=(
        "Link a meeting to a CRM record. Accepts recordName (e.g. 'Apple') "
        "or recordUuid directly — no need to look up UUIDs first."
    ),
    tags=["meetings", "link", "crm", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def link_meeting_to_record(
    uuid: str,
    recordType: RecordType,
    recordName: str | None = None,
    recordUuid: str | None = None,
) -> dict[str, Any]:
    """
    Link a meeting to a CRM record.

    Args:
        uuid: Meeting UUID.
        recordType: CRM record type (Account, Opportunity, Lead, Contact).
        recordName: CRM record name (e.g. 'Apple'). Resolved automatically.
        recordUuid: CRM record UUID (alternative to recordName).
    """
    if not recordName and not recordUuid:
        raise ToolError(
            "Provide recordName or recordUuid.",
            tool_name="link_meeting_to_record",
        )
    if recordName and not recordUuid:
        recordUuid = await _resolve_record_id(recordName)

    return await execute_graphql(
        "LinkMeetingToRecord", LINK_MEETING_TO_RECORD_MUTATION,
        {"input": {"uuid": uuid, "recordType": recordType, "recordUuid": recordUuid}},
        tool_name="link_meeting_to_record",
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="unlink_meeting_from_record",
    label="Unlink Meeting from Record",
    description="Unlink a meeting from its associated CRM record.",
    tags=["meetings", "unlink", "crm", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def unlink_meeting_from_record(uuid: str) -> dict[str, Any]:
    """
    Unlink a meeting from its CRM record.

    Args:
        uuid: Meeting UUID.
    """
    return await execute_graphql(
        "UnlinkMeetingToRecord", UNLINK_MEETING_TO_RECORD_MUTATION,
        {"input": {"uuid": uuid}}, tool_name="unlink_meeting_from_record",
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="edit_meeting_purpose",
    label="Edit Meeting Purpose",
    description=(
        "Change a meeting's purpose/category. Accepts purposeName (e.g. 'Demo') "
        "or purposeUuid directly."
    ),
    tags=["meetings", "purpose", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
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
        purposeName: Purpose name (e.g. 'Demo'). Resolved automatically.
        purposeUuid: Purpose UUID (alternative to purposeName).
    """
    if not purposeName and not purposeUuid:
        raise ToolError(
            "Provide purposeName or purposeUuid.",
            tool_name="edit_meeting_purpose",
        )
    if purposeName and not purposeUuid:
        uuids = await _resolve_purpose_uuids(purposeName)
        purposeUuid = uuids[0]

    return await execute_graphql(
        "EditMeetingPurpose", EDIT_MEETING_PURPOSE_MUTATION,
        {"input": {"uuid": uuid, "purposeUuid": purposeUuid}},
        tool_name="edit_meeting_purpose",
    )
