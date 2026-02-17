from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel

from framework.exceptions import ToolError
from framework.base_client import depends_on_client
from framework.decorators import tool
from framework.logging.enhanced_logger import get_logger
from tools.internal.graphql_helper import execute_graphql

logger = get_logger()

# Valid scope values for recurring event updates/deletes (matches GoogleCalendarUpdateScope enum)
CalendarUpdateScope = Literal["INSTANCE", "SERIES"]
# Controls Google Calendar email notifications
SendUpdates = Literal["all", "externalOnly", "none"]
# Google Calendar attendee response status
ResponseStatus = Literal["needsAction", "declined", "tentative", "accepted"]
# Supported CRM record types for meeting linking
RecordType = Literal["Account", "Opportunity", "Lead", "Contact"]


# ---------- Helper functions for LLM-friendly responses ----------


def _format_meeting(meeting: dict) -> dict:
    """
    Simplify meeting data for LLM consumption.
    Flattens nested objects and converts to readable formats.
    """
    start = datetime.fromisoformat(meeting['startDateTime'].replace('Z', '+00:00'))
    end = datetime.fromisoformat(meeting['endDateTime'].replace('Z', '+00:00'))
    duration = int((end - start).total_seconds() / 60)
    
    attendees = meeting.get('attendees', [])
    attendee_emails = [
        a.get('email', '') 
        for a in attendees[:5]
    ]
    
    return {
        'uuid': meeting['uuid'],
        'name': meeting['name'],
        'description': meeting.get('description'),
        'startDateTime': meeting.get('startDateTime'),
        'endDateTime': meeting.get('endDateTime'),
        'date': start.strftime('%Y-%m-%d'),
        'day': start.strftime('%A'),
        'time': start.strftime('%I:%M %p'),
        'duration_min': duration,
        'timezone': meeting.get('timezone', 'UTC'),
        'meeting_link': meeting.get('meetingLink'),
        'purpose': meeting['purpose']['name'] if meeting.get('purpose') else None,
        'account': meeting['closestRecord']['name'] if meeting.get('closestRecord') else None,
        'account_type': meeting['closestRecord']['type'] if meeting.get('closestRecord') else None,
        'attendees_count': len(attendees),
        'attendees_preview': attendee_emails,
        'external_count': sum(1 for a in attendees if not a.get('isInternal')),
        'internalOnly': all(a.get('isInternal') for a in attendees) if attendees else True,
        'rating': meeting['rating']['rating'] if meeting.get('rating') else None,
        'is_recurring': meeting.get('isRecurring', False),
        'has_bot_scheduled': meeting.get('hasBotScheduled', False),
        'source': meeting.get('source', 'unknown'),
    }


# ---------- Pydantic models for tool inputs ----------


class MeetingAttendeeInput(BaseModel):
    uuid: str | None = None
    name: str | None = None
    email: str | None = None
    hasAttended: bool | None = None
    responseStatus: ResponseStatus | None = None
    isInternal: bool | None = None


class MeetingRecordInput(BaseModel):
    id: str
    name: str | None = None
    type: str | None = None


class UpdateMeetingInput(BaseModel):
    name: str | None = None
    description: str | None = None
    meetingGoal: str | None = None
    meetingLink: str | None = None
    timezone: str | None = None
    startDateTime: str | None = None
    endDateTime: str | None = None
    isRecurring: bool | None = None
    recurringSettings: dict[str, Any] | None = None
    purposeUuid: str | None = None
    stage: str | None = None
    sourceRecord: dict[str, Any] | None = None
    sourceRecordId: str | None = None


class MeetingsQueryInput(BaseModel):
    name: str | None = None
    purposeUuid: str | None = None
    purposeUuids: list[str] | None = None
    rating: int | None = None
    fullDay: bool | None = None
    externalOnly: bool | None = None
    internalOnly: bool | None = None
    startDateTime: str | None = None
    endDateTime: str | None = None
    inverse: bool | None = None
    attendeeEmail: str | None = None
    recordId: str | None = None
    recordIds: list[str] | None = None
    repIds: list[str] | None = None
    responseStatus: ResponseStatus | None = None


# ---------- GraphQL documents ----------


MEETING_QUERY = """
query Meeting($uuid: ID!) {
  meeting(uuid: $uuid) {
    uuid
    name
    description
    nextSteps
    meetingGoal
    meetingLink
    timezone
    startDateTime
    endDateTime
    isRecurring
    hasBotScheduled
    recurringSettings
    purpose {
      uuid
      name
      color
      __typename
    }
    stage
    closestRecord {
      id
      name
      type
      __typename
    }
    attendees {
      uuid
      name
      email
      hasAttended
      responseStatus
      isInternal
      __typename
    }
    note {
      uuid
      __typename
    }
    agenda {
      uuid
      name
      completedAt
      order
      __typename
    }
    followUpTasks {
      uuid
      name
      completedAt
      order
      __typename
    }
    dueTasks {
      uuid
      name
      completedAt
      order
      __typename
    }
    meetingSummary {
      uuid
      createdBy {
        userId
        email
        firstName
        lastName
        __typename
      }
      __typename
    }
    assets {
      uuid
      name
      __typename
    }
    rating {
      uuid
      rating
      updatedBy {
        userId
        email
        firstName
        lastName
        __typename
      }
      __typename
    }
    source
    sourceRecord
    sourceRecordId
    updatedBy {
      userId
      email
      firstName
      lastName
      __typename
    }
    createdBy {
      userId
      email
      firstName
      lastName
      __typename
    }
    createdAt
    updatedAt
    __typename
  }
}
"""


MEETINGS_QUERY = """
query Meetings($query: MeetingsQueryInput) {
  meetings(query: $query) {
    uuid
    name
    description
    nextSteps
    meetingGoal
    meetingLink
    timezone
    startDateTime
    endDateTime
    isRecurring
    hasBotScheduled
    purpose {
      uuid
      name
      color
      __typename
    }
    stage
    closestRecord {
      id
      name
      type
      __typename
    }
    attendees {
      uuid
      name
      email
      hasAttended
      responseStatus
      isInternal
      __typename
    }
    rating {
      uuid
      rating
      updatedBy {
        userId
        email
        firstName
        lastName
        __typename
      }
      __typename
    }
    source
    createdAt
    updatedAt
    __typename
  }
}
"""

CALENDAR_SEARCH_QUERY = """
query CalendarSearch($query: CalendarSearchInput) {
  calendarSearch(query: $query) {
    uuid
    name
    description
    meetingGoal
    meetingLink
    timezone
    startDateTime
    endDateTime
    isRecurring
    hasBotScheduled
    purpose {
      uuid
      name
      color
      __typename
    }
    closestRecord {
      id
      name
      type
      __typename
    }
    attendees {
      uuid
      name
      email
      hasAttended
      responseStatus
      isInternal
      __typename
    }
    source
    sourceRecordId
    createdAt
    updatedAt
    __typename
  }
}
"""

CREATE_MEETING_IN_GOOGLE_CALENDAR_MUTATION = """
mutation CreateMeetingInGoogleCalendar($input: CreateMeetingInGoogleCalendarInput!) {
  createMeetingInGoogleCalendar(input: $input) {
    success
    eventId
    meeting {
      uuid
      name
      meetingLink
      timezone
      startDateTime
      endDateTime
      isRecurring
      hasBotScheduled
      source
      sourceRecordId
      __typename
    }
    errors
  }
}
"""

UPDATE_MEETING_IN_GOOGLE_CALENDAR_MUTATION = """
mutation UpdateMeetingInGoogleCalendar($input: UpdateMeetingInGoogleCalendarInput!) {
  updateMeetingInGoogleCalendar(input: $input) {
    success
    updatedEventId
    meeting {
      uuid
      name
      meetingLink
      timezone
      startDateTime
      endDateTime
      isRecurring
      hasBotScheduled
      source
      sourceRecordId
      __typename
    }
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
      meetingId
      botId
      title
      createdAt
      durationSeconds
      participantNames
      transcriptDownloadUrl
      videoDownloadUrl
    }
  }
}
"""

GET_TRANSCRIPT_QUERY = """
query GetTranscript($input: GetTranscriptInput!) {
  getTranscript(input: $input) {
    transcript {
      meetingId
      botId
      createdAt
      participantNames
      transcriptDownloadUrl
      videoDownloadUrl
    }
  }
}
"""

GET_TRANSCRIPT_WITH_TEXT_QUERY = """
query GetTranscriptWithText($input: GetTranscriptInput!) {
  getTranscript(input: $input) {
    transcript {
      meetingId
      botId
      createdAt
      participantNames
      transcriptDownloadUrl
      videoDownloadUrl
      text
    }
  }
}
"""

TENANT_MEETING_RECORDING_SETTINGS_QUERY = """
query TenantMeetingRecordingSettings {
  tenantMeetingRecordingSettings {
    enabled
  }
}
"""

MY_RECALL_BOT_SETTINGS_QUERY = """
query MyRecallBotSettings {
  myRecallBotSettings {
    userId
    enabled
    botName
    videoMixedLayout
    displayImageAssetUuid
  }
}
"""

PURPOSES_QUERY = """
query Purposes {
  purposes {
    uuid
    name
    color
    keywords
    __typename
  }
}
"""

SEARCH_INTEGRATION_RECORDS_QUERY = """
query SearchIntegrationRecords($input: SearchIntegrationRecordsInput!) {
  searchIntegrationRecords(input: $input) {
    id
    name
    type
    __typename
  }
}
"""



LINK_MEETING_TO_RECORD_MUTATION = """
mutation LinkMeetingToRecord($input: LinkMeetingToRecordInput!) {
  linkMeetingToRecord(input: $input) {
    meeting {
      uuid
      name
      closestRecord {
        id
        name
        type
        __typename
      }
      updatedBy {
        userId
        email
        firstName
        lastName
        __typename
      }
      updatedAt
      __typename
    }
    __typename
  }
}
"""


UNLINK_MEETING_TO_RECORD_MUTATION = """
mutation UnlinkMeetingToRecord($input: UnlinkMeetingToRecordInput!) {
  unlinkMeetingToRecord(input: $input) {
    meeting {
      uuid
      name
      closestRecord
      updatedBy {
        userId
        email
        firstName
        lastName
        __typename
      }
      updatedAt
      __typename
    }
    __typename
  }
}
"""



EDIT_MEETING_PURPOSE_MUTATION = """
mutation EditMeetingPurpose($input: EditMeetingPurposeInput!) {
  editMeetingPurpose(input: $input) {
    meeting {
      uuid
      name
      purpose {
        uuid
        name
        color
        __typename
      }
      updatedBy {
        userId
        email
        firstName
        lastName
        __typename
      }
      updatedAt
      __typename
    }
    __typename
  }
}
"""


# ---------- Tools ----------


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="get_meeting",
    label="Get Meeting",
    description="Get a specific meeting by UUID with full details including attendees, agenda, and follow-up tasks.",
    tags=["meetings", "read", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
    source_type="meetings",
)
async def get_meeting(uuid: str) -> dict[str, Any]:
    """
    Get a meeting by UUID with complete details.

    Args:
        uuid: Meeting UUID (from meetings/calendar_search results).
    """
    return await execute_graphql(
        "Meeting",
        MEETING_QUERY,
        {"uuid": uuid},
        tool_name="get_meeting",
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="meeting_purposes",
    label="List Meeting Purposes",
    description="List meeting purpose types (meeting categories) available in the tenant. Use this to map human purpose names to purpose UUIDs before filtering meetings by purposeUuid/purposeUuids.",
    tags=["meetings", "purpose", "lookup", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def meeting_purposes() -> dict[str, Any]:
    """List available meeting purposes (types) for the current tenant."""
    data = await execute_graphql(
        "Purposes",
        PURPOSES_QUERY,
        tool_name="meeting_purposes",
    )
    purposes = data.get("purposes", []) if isinstance(data, dict) else []
    return {"count": len(purposes), "purposes": purposes}


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="search_integration_records",
    label="Search Integration Records",
    description="Search for CRM/integration records (Accounts, Opportunities, Leads, Contacts) by name so you can get the record UUID (id) to use for meetings recordId/recordIds filters (closestRecordUuid).",
    tags=["meetings", "records", "lookup", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def search_integration_records(query: str, limit: int = 10) -> dict[str, Any]:
    """
    Resolve record names (e.g., Apple) to IntegrationRecord IDs.

    Args:
        query: Record name text to search (account/opportunity/lead/contact).
        limit: Maximum records to return (default: 10).
    """
    data = await execute_graphql(
        "SearchIntegrationRecords",
        SEARCH_INTEGRATION_RECORDS_QUERY,
        {"input": {"query": query}},
        tool_name="search_integration_records",
    )
    records = data.get("searchIntegrationRecords", []) if isinstance(data, dict) else []
    if isinstance(limit, int) and limit > 0:
        records = records[:limit]
    return {"count": len(records), "records": records}


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="meetings",
    label="Search Meetings",
    description="Query meetings with flexible filtering options including dates, attendees, purposes, and ratings. Returns simplified, LLM-friendly meeting data.",
    tags=["meetings", "search", "filter", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
    source_type="meetings",
)
async def meetings(
    name: str | None = None,
    purposeUuid: str | None = None,
    purposeUuids: list[str] | None = None,
    rating: int | None = None,
    fullDay: bool | None = None,
    externalOnly: bool | None = None,
    internalOnly: bool | None = None,
    startDateTime: str | None = None,
    endDateTime: str | None = None,
    inverse: bool | None = None,
    attendeeEmail: str | None = None,
    recordId: str | None = None,
    recordIds: list[str] | None = None,
    repIds: list[str] | None = None,
    responseStatus: ResponseStatus | None = None,
) -> dict[str, Any]:
    """
    Query meetings with various filtering options.
    Returns simplified format with attendee preview (first 5 names only).
    For full attendee details, use get_meeting (by uuid).

    Args:
        name: Optional meeting name contains filter.
        purposeUuid: Optional single purpose UUID (from meeting_purposes).
        purposeUuids: Optional list of purpose UUIDs (from meeting_purposes).
        rating: Optional meeting rating value.
        fullDay: Optional full-day filter (true: only full-day, false: only timed).
        externalOnly: Optional external filter. true means include only meetings with at least one external attendee.
        internalOnly: Optional internal filter. true means include only meetings with internal attendees only.
        startDateTime: Optional range start in ISO 8601.
        endDateTime: Optional range end in ISO 8601.
        inverse: Optional reverse-range mode used by historical timeline views.
        attendeeEmail: Optional attendee email filter.
        recordId: Optional single CRM record UUID (closestRecordUuid).
        recordIds: Optional list of CRM record UUIDs.
        repIds: Optional list of rep IDs (`self` is supported by API behavior).
        responseStatus: Optional attendee response status filter (needsAction, declined, tentative, accepted).
    """
    if externalOnly and internalOnly:
        raise ToolError("Invalid filter: externalOnly and internalOnly cannot both be true.")

    # Build query payload
    query_payload: dict[str, Any] = {}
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
    if inverse is not None:
        query_payload["inverse"] = inverse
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
        "Meetings",
        MEETINGS_QUERY,
        {"query": query_payload},
        tool_name="meetings",
    )
    
    # Transform to LLM-friendly format
    raw_meetings = data.get('meetings', [])
    if not raw_meetings:
        return {
            'count': 0,
            'meetings': []
        }
    
    formatted = [_format_meeting(m) for m in raw_meetings]
    
    return {
        'count': len(formatted),
        'meetings': formatted
    }


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="link_meeting_to_record",
    label="Link Meeting to Record",
    description="Link a meeting to a CRM record (Account, Opportunity, Lead, etc.).",
    tags=["meetings", "link", "crm", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def link_meeting_to_record(
    uuid: str,
    recordType: RecordType,
    recordUuid: str,
    accountUuid: str | None = None,
    opportunityUuid: str | None = None,
    leadUuid: str | None = None,
    meetingUuid: str | None = None,
) -> dict[str, Any]:
    """
    Link a meeting to a CRM record.

    Args:
        uuid: Meeting UUID to link.
        recordType: CRM record type (Account, Opportunity, Lead, Contact).
        recordUuid: CRM integration record UUID.
        accountUuid: Optional account UUID helper for account links.
        opportunityUuid: Optional opportunity UUID helper for opportunity links.
        leadUuid: Optional lead UUID helper for lead links.
        meetingUuid: Optional meeting UUID alias used by some legacy flows.
    """
    # Build input payload
    input_payload: dict[str, Any] = {
        "uuid": uuid,
        "recordType": recordType,
        "recordUuid": recordUuid,
    }
    if accountUuid is not None:
        input_payload["accountUuid"] = accountUuid
    if opportunityUuid is not None:
        input_payload["opportunityUuid"] = opportunityUuid
    if leadUuid is not None:
        input_payload["leadUuid"] = leadUuid
    if meetingUuid is not None:
        input_payload["meetingUuid"] = meetingUuid

    return await execute_graphql(
        "LinkMeetingToRecord",
        LINK_MEETING_TO_RECORD_MUTATION,
        {"input": input_payload},
        tool_name="link_meeting_to_record",
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="unlink_meeting_to_record",
    label="Unlink Meeting from Record",
    description="Unlink a meeting from its associated CRM record.",
    tags=["meetings", "unlink", "crm", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def unlink_meeting_to_record(uuid: str) -> dict[str, Any]:
    """Unlink a meeting from its associated record."""
    return await execute_graphql(
        "UnlinkMeetingToRecord",
        UNLINK_MEETING_TO_RECORD_MUTATION,
        {"input": {"uuid": uuid}},
        tool_name="unlink_meeting_to_record",
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="edit_meeting_purpose",
    label="Edit Meeting Purpose",
    description="Update the purpose/category of a meeting.",
    tags=["meetings", "purpose", "category", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def edit_meeting_purpose(uuid: str, purposeUuid: str) -> dict[str, Any]:
    """
    Edit the purpose of a meeting.

    Args:
        uuid: Meeting UUID to update.
        purposeUuid: Purpose UUID from meeting_purposes.
    """
    return await execute_graphql(
        "EditMeetingPurpose",
        EDIT_MEETING_PURPOSE_MUTATION,
        {"input": {"uuid": uuid, "purposeUuid": purposeUuid}},
        tool_name="edit_meeting_purpose",
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="calendar_search",
    label="Search Calendar",
    description="Search meetings using the calendar search index (fast) for a time range and optional filters.",
    tags=["meetings", "calendar", "search", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
    source_type="meetings",
)
async def calendar_search(
    startDateTime: str,
    endDateTime: str,
    purposeUuids: list[str] | None = None,
    fullDay: bool = False,
    externalOnly: bool = False,
    internalOnly: bool = False,
    isAttendee: bool | None = None,
    isAccepted: bool | None = None,
    isLinked: bool = True,
    repIds: list[str] | None = None,
) -> dict[str, Any]:
    """
    Search meetings using the calendar search index.

    Args:
        startDateTime: Required range start in ISO 8601.
        endDateTime: Required range end in ISO 8601.
        purposeUuids: Optional list of purpose UUIDs.
        fullDay: Optional full-day filter.
        externalOnly: Optional external filter. true means at least one external attendee.
        internalOnly: Optional internal filter. true means internal-only meetings.
        isAttendee: Optional attendee scoping flag (API-level behavior).
        isAccepted: Optional accepted-attendee scoping flag (API-level behavior).
        isLinked: Whether to include only linked meetings (default: true).
        repIds: Optional list of rep IDs.
    """
    if externalOnly and internalOnly:
        raise ToolError("Invalid filter: externalOnly and internalOnly cannot both be true.")

    query_payload: dict[str, Any] = {
        "startDateTime": startDateTime,
        "endDateTime": endDateTime,
        "fullDay": fullDay,
        "externalOnly": externalOnly,
        "internalOnly": internalOnly,
        "isLinked": isLinked,
    }
    if purposeUuids is not None:
        query_payload["purposeUuids"] = purposeUuids
    if isAttendee is not None:
        query_payload["isAttendee"] = isAttendee
    if isAccepted is not None:
        query_payload["isAccepted"] = isAccepted
    if repIds is not None:
        query_payload["repIds"] = repIds

    return await execute_graphql(
        "CalendarSearch",
        CALENDAR_SEARCH_QUERY,
        {"query": query_payload},
        tool_name="calendar_search",
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="create_meeting",
    label="Create Meeting",
    description="Create (schedule) a meeting in the user's calendar. Changes sync to Syncly automatically. Pass attendees via attendeeEmails.",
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
    stage: str | None = None,
    attendeeEmails: list[str] | None = None,
    calendarId: str | None = None,
    sendUpdates: SendUpdates | None = None,
    createMeetLink: bool = True,
    overwriteExisting: bool = False,
) -> dict[str, Any]:
    """
    Create (schedule) a meeting in Google Calendar.

    Args:
        name: Meeting title.
        startDateTime: Meeting start in ISO 8601.
        endDateTime: Meeting end in ISO 8601.
        timezone: Optional IANA timezone (e.g., America/New_York).
        description: Optional meeting description/body.
        meetingGoal: Optional meeting goal text.
        meetingLink: Optional explicit meeting URL.
        recurrence: Optional Google-style recurrence payload.
        purposeUuid: Optional purpose UUID from meeting_purposes.
        stage: Optional stage label.
        attendeeEmails: Optional attendee email list.
        calendarId: Optional target calendar ID.
        sendUpdates: Optional email update mode (all, externalOnly, none).
        createMeetLink: Whether to auto-create a Meet link (default: true).
        overwriteExisting: Whether to overwrite existing external event if linked (default: false).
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
    if stage is not None:
        meeting_payload["stage"] = stage

    input_payload: dict[str, Any] = {
        "createMeetLink": createMeetLink,
        "overwriteExisting": overwriteExisting,
        "meeting": meeting_payload,
    }
    if attendeeEmails is not None:
        input_payload["attendeeEmails"] = attendeeEmails
    if calendarId is not None:
        input_payload["calendarId"] = calendarId
    if sendUpdates is not None:
        input_payload["sendUpdates"] = sendUpdates

    return await execute_graphql(
        "CreateMeetingInGoogleCalendar",
        CREATE_MEETING_IN_GOOGLE_CALENDAR_MUTATION,
        {"input": input_payload},
        tool_name="create_meeting",
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="update_meeting",
    label="Update Meeting",
    description="Update a meeting in the user's calendar (time, name, description, attendees). Changes sync to Syncly automatically.",
    tags=["meetings", "calendar", "update", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def update_meeting(
    meetingUuid: str,
    calendarId: str | None = None,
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
    Update an existing calendar meeting.

    Use this after identifying the target meeting UUID. You can update title,
    time, timezone, description, and attendees. For recurring events, `scope`
    controls whether the update applies to only one instance or the full series.

    Args:
        meetingUuid: UUID of the meeting to update.
        calendarId: Optional calendar override.
        scope: For recurring events, `INSTANCE` updates one occurrence and
            `SERIES` updates all occurrences.
        sendUpdates: Email notification behavior (`all`, `externalOnly`, `none`).
        name: Optional new meeting title.
        description: Optional new meeting description/body.
        timezone: Optional IANA timezone.
        startDateTime: Optional new start datetime in ISO 8601.
        endDateTime: Optional new end datetime in ISO 8601.
        attendeeEmails: Optional replacement attendee email list.
    """
    input_payload: dict[str, Any] = {"meetingUuid": meetingUuid}
    if calendarId is not None:
        input_payload["calendarId"] = calendarId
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

    return await execute_graphql(
        "UpdateMeetingInGoogleCalendar",
        UPDATE_MEETING_IN_GOOGLE_CALENDAR_MUTATION,
        {"input": input_payload},
        tool_name="update_meeting",
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="delete_meeting",
    label="Delete Meeting",
    description="Delete (cancel) a meeting from the user's calendar. Changes sync to Syncly automatically.",
    tags=["meetings", "calendar", "delete", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def delete_meeting(
    meetingUuid: str,
    calendarId: str | None = None,
    scope: CalendarUpdateScope | None = None,
    sendUpdates: SendUpdates | None = None,
) -> dict[str, Any]:
    """
    Delete (cancel) a calendar meeting by UUID.

    Use when the user explicitly asks to cancel/remove a meeting. For recurring
    events, `scope` determines whether one instance or the entire series is
    deleted.

    Args:
        meetingUuid: UUID of the meeting to delete.
        calendarId: Optional calendar override.
        scope: Recurrence scope (`INSTANCE` or `SERIES`).
        sendUpdates: Email notification behavior (`all`, `externalOnly`, `none`).
    """
    input_payload: dict[str, Any] = {"meetingUuid": meetingUuid}
    if calendarId is not None:
        input_payload["calendarId"] = calendarId
    if scope is not None:
        input_payload["scope"] = scope
    if sendUpdates is not None:
        input_payload["sendUpdates"] = sendUpdates

    return await execute_graphql(
        "DeleteMeetingInGoogleCalendar",
        DELETE_MEETING_IN_GOOGLE_CALENDAR_MUTATION,
        {"input": input_payload},
        tool_name="delete_meeting",
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="schedule_bot_for_meeting",
    label="Schedule Meeting Bot",
    description="Schedule (or immediately create) a Recall recording bot for a meeting.",
    tags=["meetings", "recall", "bot", "create", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def schedule_bot_for_meeting(
    meetingUuid: str,
    forAllFutureInstances: bool = False,
) -> dict[str, Any]:
    """
    Schedule a Recall recording bot for a meeting.

    Use this when call recording is required. If `forAllFutureInstances` is
    true, recurring-meeting behavior is applied to future instances too.
    """
    return await execute_graphql(
        "ScheduleBotForMeeting",
        SCHEDULE_BOT_FOR_MEETING_MUTATION,
        {"input": {"meetingUuid": meetingUuid, "forAllFutureInstances": forAllFutureInstances}},
        tool_name="schedule_bot_for_meeting",
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="delete_bot_for_meeting",
    label="Remove Meeting Bot",
    description="Remove/cancel a Recall recording bot for a meeting.",
    tags=["meetings", "recall", "bot", "delete", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def delete_bot_for_meeting(
    meetingUuid: str,
    forAllFutureInstances: bool = False,
) -> dict[str, Any]:
    """
    Remove a Recall recording bot from a meeting.

    Use this when recording should be disabled for a meeting. If
    `forAllFutureInstances` is true, the removal applies to future recurring
    instances as well.
    """
    return await execute_graphql(
        "DeleteBotForMeeting",
        DELETE_BOT_FOR_MEETING_MUTATION,
        {"input": {"meetingUuid": meetingUuid, "forAllFutureInstances": forAllFutureInstances}},
        tool_name="delete_bot_for_meeting",
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="get_transcripts",
    label="List Meeting Transcripts",
    description="List available transcripts for a meeting or an account (summary list).",
    tags=["meetings", "recall", "transcript", "list", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def get_transcripts(
    meetingId: str | None = None,
    accountId: str | None = None,
) -> dict[str, Any]:
    """
    List transcript summaries for a meeting or account.

    Args:
        meetingId: Optional meeting UUID.
        accountId: Optional account UUID. Provide meetingId or accountId.
    """
    if not meetingId and not accountId:
        raise ToolError(
            "Provide meetingId or accountId",
            tool_name="get_transcripts",
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    input_payload: dict[str, Any] = {}
    if meetingId:
        input_payload["meetingId"] = meetingId
    if accountId:
        input_payload["accountId"] = accountId
    return await execute_graphql(
        "GetTranscripts",
        GET_TRANSCRIPTS_QUERY,
        {"input": input_payload},
        tool_name="get_transcripts",
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="get_transcript",
    label="Get Meeting Transcript",
    description="Get a single transcript by botId (optionally include transcript text for summarization).",
    tags=["meetings", "recall", "transcript", "read", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def get_transcript(
    botId: str,
    include_text: bool = True,
) -> dict[str, Any]:
    """
    Get a single transcript by bot ID.

    Args:
        botId: Recall bot ID (from get_transcripts result).
        include_text: Include full transcript text in response (default: true).
    """
    query = GET_TRANSCRIPT_WITH_TEXT_QUERY if include_text else GET_TRANSCRIPT_QUERY
    operation = "GetTranscriptWithText" if include_text else "GetTranscript"
    return await execute_graphql(
        operation,
        query,
        {"input": {"botId": botId}},
        tool_name="get_transcript",
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="tenant_meeting_recording_settings",
    label="Get Recording Settings",
    description="Check whether meeting recording is enabled for the tenant.",
    tags=["meetings", "recall", "settings", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def tenant_meeting_recording_settings() -> dict[str, Any]:
    """
    Return tenant-level recording availability.

    Use this to explain whether recording/bot scheduling is generally enabled
    for the workspace before attempting bot operations.
    """
    return await execute_graphql(
        "TenantMeetingRecordingSettings",
        TENANT_MEETING_RECORDING_SETTINGS_QUERY,
        tool_name="tenant_meeting_recording_settings",
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="my_recall_bot_settings",
    label="Get Recall Bot Settings",
    description="Read the current user's Recall bot settings (enabled/name/layout/image).",
    tags=["meetings", "recall", "settings", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def my_recall_bot_settings() -> dict[str, Any]:
    """
    Return the current user's Recall bot settings.

    Includes whether bots are enabled plus user-specific defaults (name, layout,
    display image asset) that affect scheduled bot behavior.
    """
    return await execute_graphql(
        "MyRecallBotSettings",
        MY_RECALL_BOT_SETTINGS_QUERY,
        tool_name="my_recall_bot_settings",
    )
