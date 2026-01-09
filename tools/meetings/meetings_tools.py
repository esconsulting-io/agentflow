from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field

from framework.exceptions import ToolError
from framework.base_client import depends_on_client
from framework.decorators import tool
from framework.llm.tool_context import get_bearer_token
from framework.logging.enhanced_logger import get_logger
from tools.graphql.client_singleton import get_graphql_client

logger = get_logger()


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
        'purpose': meeting['purpose']['name'] if meeting.get('purpose') else None,
        'account': meeting['closestRecord']['name'] if meeting.get('closestRecord') else None,
        'account_type': meeting['closestRecord']['type'] if meeting.get('closestRecord') else None,
        'attendees_count': len(attendees),
        'attendees_preview': attendee_emails,
        'external_count': sum(1 for a in attendees if not a.get('isInternal')),
        'rating': meeting['rating']['rating'] if meeting.get('rating') else None,
        'is_recurring': meeting.get('isRecurring', False),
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


class NewMeetingInput(BaseModel):
    name: str = Field(..., description="Meeting name")
    description: str | None = None
    meetingGoal: str | None = None
    meetingLink: str | None = None
    timezone: str = Field(default="America/New_York", description="Timezone for the meeting")
    startDateTime: str = Field(..., description="ISO datetime for meeting start")
    endDateTime: str = Field(..., description="ISO datetime for meeting end")
    isRecurring: bool = Field(default=False, description="Whether this is a recurring meeting")
    recurringSettings: dict[str, Any] | None = None
    purposeUuid: str | None = None
    stage: str | None = None
    source: str = Field(default="syncly", description="Source identifier")
    sourceRecord: dict[str, Any] | None = None
    sourceRecordId: str | None = None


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


class CalendarSearchInput(BaseModel):
    startDateTime: str = Field(..., description="ISO datetime for search start")
    endDateTime: str = Field(..., description="ISO datetime for search end")
    purposeUuids: list[str] | None = None
    fullDay: bool = Field(default=False)
    externalOnly: bool = Field(default=False)
    internalOnly: bool = Field(default=False)
    isAttendee: bool | None = None
    isAccepted: bool | None = None
    isLinked: bool = Field(default=True)
    repIds: list[str] | None = None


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
    timezone
    startDateTime
    endDateTime
    isRecurring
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


CALENDAR_SEARCH_QUERY = """
query CalendarSearch($query: CalendarSearchInput!) {
  calendarSearch(query: $query) {
    uuid
    name
    description
    meetingGoal
    timezone
    startDateTime
    endDateTime
    isRecurring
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
      __typename
    }
    source
    createdBy {
      userId
      email
      firstName
      lastName
      __typename
    }
    createdAt
    __typename
  }
}
"""


MEETINGS_PAGINATION_QUERY = """
query MeetingsPagination($query: PaginatedMeetingsInput) {
  paginatedMeetings(query: $query) {
    data {
      uuid
      name
      description
      nextSteps
      meetingGoal
      timezone
      startDateTime
      endDateTime
      isRecurring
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
      dueTasksSummary {
        total
        completed
        pending
        overdue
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
    pagination {
      offset
      limit
      total
      __typename
    }
    __typename
  }
}
"""


MEETINGS_CADENCE_QUERY = """
query MeetingsCadence($input: MeetingsCadenceInput!) {
  meetingsCadence(input: $input) {
    uuid
    name
    description
    timezone
    startDateTime
    endDateTime
    isRecurring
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
    __typename
  }
}
"""


NEW_MEETING_MUTATION = """
mutation NewMeeting($input: NewMeetingInput!) {
  newMeeting(input: $input) {
    meeting {
      uuid
      name
      description
      meetingGoal
      timezone
      startDateTime
      endDateTime
      isRecurring
      purpose {
        uuid
        name
        color
        __typename
      }
      stage
      source
      sourceRecord
      sourceRecordId
      createdBy {
        userId
        email
        firstName
        lastName
        __typename
      }
      createdAt
      __typename
    }
    __typename
  }
}
"""


UPDATE_MEETING_MUTATION = """
mutation UpdateMeeting($uuid: ID!, $input: UpdateMeetingInput!) {
  updateMeeting(uuid: $uuid, input: $input) {
    meeting {
      uuid
      name
      description
      meetingGoal
      meetingLink
      timezone
      startDateTime
      endDateTime
      isRecurring
      purpose {
        uuid
        name
        color
        __typename
      }
      stage
      sourceRecord
      sourceRecordId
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


DELETE_MEETING_MUTATION = """
mutation DeleteMeeting($uuid: ID!) {
  deleteMeeting(uuid: $uuid) {
    success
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
)
async def get_meeting(uuid: str) -> dict[str, Any]:
    """Get a meeting by UUID with complete details."""
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="get_meeting")
    data = await client.execute("Meeting", MEETING_QUERY, {"uuid": uuid}, profile="default")
    return data


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="meetings",
    description="Query meetings with flexible filtering options including dates, attendees, purposes, and ratings. Returns simplified, LLM-friendly meeting data.",
    tags=["meetings", "search", "filter", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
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
    responseStatus: str | None = None,
) -> dict[str, Any]:
    """
    Query meetings with various filtering options.
    Returns simplified format with attendee preview (first 5 names only).
    For full attendee details, use get_meeting_attendees tool.
    """
    client = await get_graphql_client()

    # Build query payload
    query_payload = {"offset": offset}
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
    name="calendar_search",
    description="Search meetings within a specific date range. Returns simplified, LLM-friendly meeting data. Use get_meeting_attendees for detailed attendee info.",
    tags=["meetings", "calendar", "date", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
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
    Search meetings within a calendar date range.
    Returns simplified format with attendee preview (first 5 names only).
    For full attendee details, use get_meeting_attendees tool.
    """
    client = await get_graphql_client()

    # Build query payload
    query_payload = {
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

    if client is None:
        raise ToolError("GraphQL client not available", tool_name="calendar_search")
    bearer_token = get_bearer_token()
    data = await client.execute(
        "CalendarSearch",
        CALENDAR_SEARCH_QUERY,
        {"query": query_payload},
        profile="default",
        bearer_token_override=bearer_token,
    )
    
    # Transform to LLM-friendly format
    raw_meetings = data.get('calendarSearch', [])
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
    name="paginated_meetings",
    description="Get meetings with pagination support for large result sets.",
    tags=["meetings", "pagination", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def paginated_meetings(
    startDateTime: str | None = None,
    recordId: str | None = None,
    endDateTime: str | None = None,
    purposeUuids: list[str] | None = None,
    fullDay: bool | None = None,
    externalOnly: bool = False,
    internalOnly: bool = False,
    isAttendee: bool | None = None,
    isAccepted: bool | None = None,
    repIds: list[str] | None = None,
    attendeeEmail: str | None = None,
    inverse: bool | None = None,
    responseStatus: str | None = None,
    offset: int = 0,
) -> dict[str, Any]:
    """Get paginated meetings with filtering options."""
    client = await get_graphql_client()

    # Build query payload
    query_payload = {
        "externalOnly": externalOnly,
        "internalOnly": internalOnly,
        "offset": offset,
    }
    if startDateTime is not None:
        query_payload["startDateTime"] = startDateTime
    if recordId is not None:
        query_payload["recordId"] = recordId
    if endDateTime is not None:
        query_payload["endDateTime"] = endDateTime
    if purposeUuids is not None:
        query_payload["purposeUuids"] = purposeUuids
    if fullDay is not None:
        query_payload["fullDay"] = fullDay
    if isAttendee is not None:
        query_payload["isAttendee"] = isAttendee
    if isAccepted is not None:
        query_payload["isAccepted"] = isAccepted
    if repIds is not None:
        query_payload["repIds"] = repIds
    if attendeeEmail is not None:
        query_payload["attendeeEmail"] = attendeeEmail
    if inverse is not None:
        query_payload["inverse"] = inverse
    if responseStatus is not None:
        query_payload["responseStatus"] = responseStatus

    if client is None:
        raise ToolError("GraphQL client not available", tool_name="paginated_meetings")
    data = await client.execute(
        "MeetingsPagination",
        MEETINGS_PAGINATION_QUERY,
        {"query": query_payload},
        profile="default",
    )
    return data


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="meetings_cadence",
    description="Get meetings cadence for a specific record to analyze meeting frequency patterns.",
    tags=["meetings", "cadence", "analytics", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def meetings_cadence(recordId: str, purposeUuid: str) -> dict[str, Any]:
    """Get meetings cadence for a record and purpose combination."""
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="meetings_cadence")

    input_payload = {"recordId": recordId, "purposeUuid": purposeUuid}
    bearer_token = get_bearer_token()
    data = await client.execute(
        "MeetingsCadence",
        MEETINGS_CADENCE_QUERY,
        {"input": input_payload},
        profile="default",
        bearer_token_override=bearer_token,
    )
    return data


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="create_meeting",
    description="Create a new meeting with all necessary details.",
    tags=["meetings", "create", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def create_meeting(
    name: str,
    startDateTime: str,
    endDateTime: str,
    description: str | None = None,
    meetingGoal: str | None = None,
    meetingLink: str | None = None,
    timezone: str = "America/New_York",
    isRecurring: bool = False,
    recurringSettings: dict[str, Any] | None = None,
    purposeUuid: str | None = None,
    stage: str | None = None,
    source: str = "syncly",
    sourceRecord: dict[str, Any] | None = None,
    sourceRecordId: str | None = None,
) -> dict[str, Any]:
    """Create a new meeting."""
    client = await get_graphql_client()

    # Build input payload
    input_payload = {
        "name": name,
        "timezone": timezone,
        "startDateTime": startDateTime,
        "endDateTime": endDateTime,
        "isRecurring": isRecurring,
        "source": source,
    }
    if description is not None:
        input_payload["description"] = description
    if meetingGoal is not None:
        input_payload["meetingGoal"] = meetingGoal
    if meetingLink is not None:
        input_payload["meetingLink"] = meetingLink
    if recurringSettings is not None:
        input_payload["recurringSettings"] = recurringSettings
    if purposeUuid is not None:
        input_payload["purposeUuid"] = purposeUuid
    if stage is not None:
        input_payload["stage"] = stage
    if sourceRecord is not None:
        input_payload["sourceRecord"] = sourceRecord
    if sourceRecordId is not None:
        input_payload["sourceRecordId"] = sourceRecordId

    if client is None:
        raise ToolError("GraphQL client not available", tool_name="create_meeting")
    bearer_token = get_bearer_token()
    data = await client.execute("NewMeeting", NEW_MEETING_MUTATION, {"input": input_payload}, profile="default", bearer_token_override=bearer_token)
    return data


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="update_meeting",
    description="Update an existing meeting by UUID.",
    tags=["meetings", "update", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def update_meeting(
    uuid: str,
    name: str | None = None,
    description: str | None = None,
    meetingGoal: str | None = None,
    meetingLink: str | None = None,
    timezone: str | None = None,
    startDateTime: str | None = None,
    endDateTime: str | None = None,
    isRecurring: bool | None = None,
    recurringSettings: dict[str, Any] | None = None,
    purposeUuid: str | None = None,
    stage: str | None = None,
    sourceRecord: dict[str, Any] | None = None,
    sourceRecordId: str | None = None,
) -> dict[str, Any]:
    """Update an existing meeting."""
    client = await get_graphql_client()

    # Build input payload
    input_payload = {}
    if name is not None:
        input_payload["name"] = name
    if description is not None:
        input_payload["description"] = description
    if meetingGoal is not None:
        input_payload["meetingGoal"] = meetingGoal
    if meetingLink is not None:
        input_payload["meetingLink"] = meetingLink
    if timezone is not None:
        input_payload["timezone"] = timezone
    if startDateTime is not None:
        input_payload["startDateTime"] = startDateTime
    if endDateTime is not None:
        input_payload["endDateTime"] = endDateTime
    if isRecurring is not None:
        input_payload["isRecurring"] = isRecurring
    if recurringSettings is not None:
        input_payload["recurringSettings"] = recurringSettings
    if purposeUuid is not None:
        input_payload["purposeUuid"] = purposeUuid
    if stage is not None:
        input_payload["stage"] = stage
    if sourceRecord is not None:
        input_payload["sourceRecord"] = sourceRecord
    if sourceRecordId is not None:
        input_payload["sourceRecordId"] = sourceRecordId

    if not input_payload:
        raise ToolError(
            message="No fields provided to update",
            tool_name="update_meeting",
            details={"uuid": uuid},
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    if client is None:
        raise ToolError("GraphQL client not available", tool_name="update_meeting")
    bearer_token = get_bearer_token()
    data = await client.execute(
        "UpdateMeeting",
        UPDATE_MEETING_MUTATION,
        {"uuid": uuid, "input": input_payload},
        profile="default",
        bearer_token_override=bearer_token,
    )
    return data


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
    name="get_meeting_attendees",
    description="Get detailed attendee information for a specific meeting including names, emails, response status, and whether they're internal/external.",
    tags=["meetings", "attendees", "details", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def get_meeting_attendees(uuid: str) -> dict[str, Any]:
    """
    Get detailed attendee information for a meeting.
    Use this when user asks specifically about who attended, email addresses, or response statuses.
    """
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="get_meeting_attendees")
    
    # Query for meeting with full attendee details
    bearer_token = get_bearer_token()
    data = await client.execute("Meeting", MEETING_QUERY, {"uuid": uuid}, profile="default", bearer_token_override=bearer_token)
    
    meeting = data.get('meeting')
    if not meeting:
        return {'error': 'Meeting not found', 'uuid': uuid}
    
    attendees = meeting.get('attendees', [])
    
    # Format attendees for LLM
    formatted_attendees = []
    for a in attendees:
        formatted_attendees.append({
            'name': a.get('name') or a.get('email', '').split('@')[0],
            'email': a.get('email'),
            'response': a.get('responseStatus'),  # accepted, declined, tentative, needsAction
            'is_internal': a.get('isInternal', False),
            'is_organizer': a.get('isOrganizer', False),
            'has_attended': a.get('hasAttended', False),
        })
    
    # Summary stats
    return {
        'meeting_uuid': uuid,
        'meeting_name': meeting.get('name'),
        'total_attendees': len(formatted_attendees),
        'stats': {
            'internal': sum(1 for a in formatted_attendees if a['is_internal']),
            'external': sum(1 for a in formatted_attendees if not a['is_internal']),
            'accepted': sum(1 for a in formatted_attendees if a['response'] == 'accepted'),
            'declined': sum(1 for a in formatted_attendees if a['response'] == 'declined'),
            'tentative': sum(1 for a in formatted_attendees if a['response'] == 'tentative'),
            'no_response': sum(1 for a in formatted_attendees if a['response'] == 'needsAction'),
        },
        'attendees': formatted_attendees
    }


@depends_on_client("graphql")
@tool(
    agent="MeetingsAgent",
    name="delete_meeting",
    description="Delete a meeting by UUID.",
    tags=["meetings", "delete", "graphql"],
    group="Meetings",
    icon="google_calendar",
    icon_type="custom",
)
async def delete_meeting(uuid: str) -> dict[str, Any]:
    """Delete a meeting by UUID."""
    client = await get_graphql_client()
    if client is None:
        raise ToolError("GraphQL client not available", tool_name="delete_meeting")
    bearer_token = get_bearer_token()
    data = await client.execute("DeleteMeeting", DELETE_MEETING_MUTATION, {"uuid": uuid}, profile="default", bearer_token_override=bearer_token)
    return data
