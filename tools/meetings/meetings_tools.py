from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from framework.exceptions import ToolError
from framework.base_client import depends_on_client
from framework.decorators import tool
from framework.context.tool_context import get_bearer_token
from framework.logging.enhanced_logger import get_logger
from tools.graphql.client_singleton import get_graphql_client

logger = get_logger()

# Valid scope values for recurring event updates/deletes (matches GoogleCalendarUpdateScope enum)
CalendarUpdateScope = Literal["INSTANCE", "SERIES"]
# Controls Google Calendar email notifications
SendUpdates = Literal["all", "externalOnly", "none"]
# Google Calendar attendee response status
ResponseStatus = Literal["needsAction", "declined", "tentative", "accepted"]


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
    responseStatus: str | None = None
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
    isAttendee: bool | None = None
    isAccepted: bool | None = None
    startDateTime: str | None = None
    endDateTime: str | None = None
    inverse: bool | None = None
    attendeeEmail: str | None = None
    recordId: str | None = None
    recordIds: list[str] | None = None
    repIds: list[str] | None = None
    offset: int = Field(default=0, ge=0)
    responseStatus: str | None = None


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

GOOGLE_CALENDAR_EVENT_QUERY = """
query GoogleCalendarEvent($eventId: ID!, $calendarId: String) {
  googleCalendarEvent(eventId: $eventId, calendarId: $calendarId)
}
"""

GOOGLE_CALENDAR_EVENT_INSTANCES_QUERY = """
query GoogleCalendarEventInstances(
  $eventId: ID!
  $calendarId: String
  $timeMin: String
  $timeMax: String
  $maxResults: Int
) {
  googleCalendarEventInstances(
    eventId: $eventId
    calendarId: $calendarId
    timeMin: $timeMin
    timeMax: $timeMax
    maxResults: $maxResults
  )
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


EDIT_MEETING_NEXT_STEPS_MUTATION = """
mutation EditMeetingNextSteps($input: EditMeetingNextStepsInput!) {
  editMeetingNextSteps(input: $input) {
    meeting {
      uuid
      name
      nextSteps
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


LINK_MEETING_TO_CLOSEST_RECORD_MUTATION = """
mutation LinkMeetingToClosestRecord($input: LinkMeetingToClosestRecordInput!) {
  linkMeetingToClosestRecord(input: $input) {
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
    description="Get a specific meeting by UUID with full details including attendees, agenda, and follow-up tasks.",
    tags=["meetings", "read", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
    source_type="meetings",
)
async def get_meeting(uuid: str) -> dict[str, Any]:
    """Get a meeting by UUID with complete details."""
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="get_meeting")
    bearer_token = get_bearer_token()
    data = await client.execute(
        "Meeting",
        MEETING_QUERY,
        {"uuid": uuid},
        profile="default",
        bearer_token_override=bearer_token,
    )
    return data


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="meeting_purposes",
    description="List meeting purpose types (meeting categories) available in the tenant. Use this to map human purpose names to purpose UUIDs before filtering meetings by purposeUuid/purposeUuids.",
    tags=["meetings", "purpose", "lookup", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def meeting_purposes() -> dict[str, Any]:
    """List available meeting purposes (types) for the current tenant."""
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="meeting_purposes")
    bearer_token = get_bearer_token()
    data = await client.execute(
        "Purposes",
        PURPOSES_QUERY,
        variables=None,
        profile="default",
        bearer_token_override=bearer_token,
    )
    purposes = data.get("purposes", []) if isinstance(data, dict) else []
    return {"count": len(purposes), "purposes": purposes}


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="search_integration_records",
    description="Search for CRM/integration records (Accounts, Opportunities, Leads, Contacts) by name so you can get the record UUID (id) to use for meetings recordId/recordIds filters (closestRecordUuid).",
    tags=["meetings", "records", "lookup", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def search_integration_records(query: str, limit: int = 10) -> dict[str, Any]:
    """Resolve human record names (e.g., Apple) to IntegrationRecord IDs."""
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="search_integration_records")
    bearer_token = get_bearer_token()
    data = await client.execute(
        "SearchIntegrationRecords",
        SEARCH_INTEGRATION_RECORDS_QUERY,
        variables={"input": {"query": query}},
        profile="default",
        bearer_token_override=bearer_token,
    )
    records = data.get("searchIntegrationRecords", []) if isinstance(data, dict) else []
    if isinstance(limit, int) and limit > 0:
        records = records[:limit]
    return {"count": len(records), "records": records}


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="meetings",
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
    isAttendee: bool | None = None,
    isAccepted: bool | None = None,
    startDateTime: str | None = None,
    endDateTime: str | None = None,
    inverse: bool | None = None,
    attendeeEmail: str | None = None,
    recordId: str | None = None,
    recordIds: list[str] | None = None,
    repIds: list[str] | None = None,
    offset: int = 0,
    responseStatus: ResponseStatus | None = None,
) -> dict[str, Any]:
    """
    Query meetings with various filtering options.
    Returns simplified format with attendee preview (first 5 names only).
    For full attendee details, use get_meeting (by uuid).
    """
    client = await get_graphql_client()

    # Build query payload
    query_payload: dict[str, Any] = {"offset": offset}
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
    if isAttendee is not None:
        query_payload["isAttendee"] = isAttendee
    if isAccepted is not None:
        query_payload["isAccepted"] = isAccepted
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

    if client is None:
        raise ToolError("GraphQL client not available", tool_name="meetings")
    bearer_token = get_bearer_token()
    data = await client.execute("Meetings", MEETINGS_QUERY, {"query": query_payload}, profile="default", bearer_token_override=bearer_token)
    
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
    name="edit_meeting_next_steps",
    description="Update the next steps for a meeting.",
    tags=["meetings", "next_steps", "follow_up", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def edit_meeting_next_steps(uuid: str, nextSteps: str) -> dict[str, Any]:
    """Edit the next steps for a meeting."""
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="edit_meeting_next_steps")

    input_payload = {"uuid": uuid, "nextSteps": nextSteps}
    bearer_token = get_bearer_token()
    data = await client.execute(
        "EditMeetingNextSteps",
        EDIT_MEETING_NEXT_STEPS_MUTATION,
        {"input": input_payload},
        profile="default",
        bearer_token_override=bearer_token,
    )
    return data


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="link_meeting_to_record",
    description="Link a meeting to a CRM record (Account, Opportunity, Lead, etc.).",
    tags=["meetings", "link", "crm", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def link_meeting_to_record(
    uuid: str,
    recordType: str,
    recordUuid: str,
    accountUuid: str | None = None,
    opportunityUuid: str | None = None,
    leadUuid: str | None = None,
    meetingUuid: str | None = None,
) -> dict[str, Any]:
    """Link a meeting to a CRM record."""
    client = await get_graphql_client()

    # Build input payload
    input_payload = {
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

    if client is None:
        raise ToolError("GraphQL client not available", tool_name="link_meeting_to_record")
    bearer_token = get_bearer_token()
    data = await client.execute(
        "LinkMeetingToRecord",
        LINK_MEETING_TO_RECORD_MUTATION,
        {"input": input_payload},
        profile="default",
        bearer_token_override=bearer_token,
    )
    return data


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="unlink_meeting_to_record",
    description="Unlink a meeting from its associated CRM record.",
    tags=["meetings", "unlink", "crm", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def unlink_meeting_to_record(uuid: str) -> dict[str, Any]:
    """Unlink a meeting from its associated record."""
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="unlink_meeting_to_record")

    input_payload = {"uuid": uuid}
    bearer_token = get_bearer_token()
    data = await client.execute(
        "UnlinkMeetingToRecord",
        UNLINK_MEETING_TO_RECORD_MUTATION,
        {"input": input_payload},
        profile="default",
        bearer_token_override=bearer_token,
    )
    return data


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="link_meeting_to_closest_record",
    description="Automatically link a meeting to the closest matching CRM record.",
    tags=["meetings", "auto_link", "crm", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def link_meeting_to_closest_record(uuid: str) -> dict[str, Any]:
    """Link a meeting to its closest matching record."""
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="link_meeting_to_closest_record")

    input_payload = {"uuid": uuid}
    bearer_token = get_bearer_token()
    data = await client.execute(
        "LinkMeetingToClosestRecord",
        LINK_MEETING_TO_CLOSEST_RECORD_MUTATION,
        {"input": input_payload},
        profile="default",
        bearer_token_override=bearer_token,
    )
    return data


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="edit_meeting_purpose",
    description="Update the purpose/category of a meeting.",
    tags=["meetings", "purpose", "category", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def edit_meeting_purpose(uuid: str, purposeUuid: str) -> dict[str, Any]:
    """Edit the purpose of a meeting."""
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="edit_meeting_purpose")

    input_payload = {"uuid": uuid, "purposeUuid": purposeUuid}
    bearer_token = get_bearer_token()
    data = await client.execute(
        "EditMeetingPurpose",
        EDIT_MEETING_PURPOSE_MUTATION,
        {"input": input_payload},
        profile="default",
        bearer_token_override=bearer_token,
    )
    return data


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="calendar_search",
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
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="calendar_search")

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

    bearer_token = get_bearer_token()
    return await client.execute(
        "CalendarSearch",
        CALENDAR_SEARCH_QUERY,
        {"query": query_payload},
        profile="default",
        bearer_token_override=bearer_token,
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="google_calendar_event",
    description="Fetch a raw Google Calendar event by eventId (JSON).",
    tags=["meetings", "calendar", "google", "read", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def google_calendar_event(eventId: str, calendarId: str | None = None) -> dict[str, Any]:
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="google_calendar_event")
    bearer_token = get_bearer_token()
    return await client.execute(
        "GoogleCalendarEvent",
        GOOGLE_CALENDAR_EVENT_QUERY,
        {"eventId": eventId, "calendarId": calendarId},
        profile="default",
        bearer_token_override=bearer_token,
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="google_calendar_event_instances",
    description="Fetch raw Google Calendar event instances for a recurring event (JSON).",
    tags=["meetings", "calendar", "google", "read", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def google_calendar_event_instances(
    eventId: str,
    calendarId: str | None = None,
    timeMin: str | None = None,
    timeMax: str | None = None,
    maxResults: int | None = None,
) -> dict[str, Any]:
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="google_calendar_event_instances")
    bearer_token = get_bearer_token()
    return await client.execute(
        "GoogleCalendarEventInstances",
        GOOGLE_CALENDAR_EVENT_INSTANCES_QUERY,
        {
            "eventId": eventId,
            "calendarId": calendarId,
            "timeMin": timeMin,
            "timeMax": timeMax,
            "maxResults": maxResults,
        },
        profile="default",
        bearer_token_override=bearer_token,
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="create_meeting",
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
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="create_meeting")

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

    bearer_token = get_bearer_token()
    return await client.execute(
        "CreateMeetingInGoogleCalendar",
        CREATE_MEETING_IN_GOOGLE_CALENDAR_MUTATION,
        {"input": input_payload},
        profile="default",
        bearer_token_override=bearer_token,
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="update_meeting",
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
    Args:
        meetingUuid: UUID of the meeting to update
        scope: For recurring events: INSTANCE (this instance only) or SERIES (all instances)
    """
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="update_meeting")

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

    bearer_token = get_bearer_token()
    return await client.execute(
        "UpdateMeetingInGoogleCalendar",
        UPDATE_MEETING_IN_GOOGLE_CALENDAR_MUTATION,
        {"input": input_payload},
        profile="default",
        bearer_token_override=bearer_token,
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="delete_meeting",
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
    Args:
        meetingUuid: UUID of the meeting to delete
        scope: For recurring events: INSTANCE (this instance only) or SERIES (all instances)
    """
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="delete_meeting")

    input_payload: dict[str, Any] = {"meetingUuid": meetingUuid}
    if calendarId is not None:
        input_payload["calendarId"] = calendarId
    if scope is not None:
        input_payload["scope"] = scope
    if sendUpdates is not None:
        input_payload["sendUpdates"] = sendUpdates

    bearer_token = get_bearer_token()
    return await client.execute(
        "DeleteMeetingInGoogleCalendar",
        DELETE_MEETING_IN_GOOGLE_CALENDAR_MUTATION,
        {"input": input_payload},
        profile="default",
        bearer_token_override=bearer_token,
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="schedule_bot_for_meeting",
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
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="schedule_bot_for_meeting")
    bearer_token = get_bearer_token()
    return await client.execute(
        "ScheduleBotForMeeting",
        SCHEDULE_BOT_FOR_MEETING_MUTATION,
        {"input": {"meetingUuid": meetingUuid, "forAllFutureInstances": forAllFutureInstances}},
        profile="default",
        bearer_token_override=bearer_token,
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="delete_bot_for_meeting",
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
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="delete_bot_for_meeting")
    bearer_token = get_bearer_token()
    return await client.execute(
        "DeleteBotForMeeting",
        DELETE_BOT_FOR_MEETING_MUTATION,
        {"input": {"meetingUuid": meetingUuid, "forAllFutureInstances": forAllFutureInstances}},
        profile="default",
        bearer_token_override=bearer_token,
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="get_transcripts",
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
    if not meetingId and not accountId:
        raise ToolError(
            "Provide meetingId or accountId",
            tool_name="get_transcripts",
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="get_transcripts")
    bearer_token = get_bearer_token()
    input_payload: dict[str, Any] = {}
    if meetingId:
        input_payload["meetingId"] = meetingId
    if accountId:
        input_payload["accountId"] = accountId
    return await client.execute(
        "GetTranscripts",
        GET_TRANSCRIPTS_QUERY,
        {"input": input_payload},
        profile="default",
        bearer_token_override=bearer_token,
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="get_transcript",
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
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="get_transcript")
    bearer_token = get_bearer_token()
    query = GET_TRANSCRIPT_WITH_TEXT_QUERY if include_text else GET_TRANSCRIPT_QUERY
    operation = "GetTranscriptWithText" if include_text else "GetTranscript"
    return await client.execute(
        operation,
        query,
        {"input": {"botId": botId}},
        profile="default",
        bearer_token_override=bearer_token,
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="tenant_meeting_recording_settings",
    description="Check whether meeting recording is enabled for the tenant.",
    tags=["meetings", "recall", "settings", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def tenant_meeting_recording_settings() -> dict[str, Any]:
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="tenant_meeting_recording_settings")
    bearer_token = get_bearer_token()
    return await client.execute(
        "TenantMeetingRecordingSettings",
        TENANT_MEETING_RECORDING_SETTINGS_QUERY,
        variables=None,
        profile="default",
        bearer_token_override=bearer_token,
    )


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="my_recall_bot_settings",
    description="Read the current user's Recall bot settings (enabled/name/layout/image).",
    tags=["meetings", "recall", "settings", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def my_recall_bot_settings() -> dict[str, Any]:
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="my_recall_bot_settings")
    bearer_token = get_bearer_token()
    return await client.execute(
        "MyRecallBotSettings",
        MY_RECALL_BOT_SETTINGS_QUERY,
        variables=None,
        profile="default",
        bearer_token_override=bearer_token,
    )
