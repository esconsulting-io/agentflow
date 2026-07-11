"""Unit coverage for tools.meetings.meetings_tools.create_meeting.

Covers the attachment passthrough that bridges
``draft_meeting_invite.content.attachments`` (materialized to ``file_id``
by the streaming middleware) into the GraphQL ``NewMeetingInput.attachments``
field. The tool's snake_case ``file_id`` keys map to the GraphQL schema's
camelCase ``fileId`` keys; entries without a ``file_id`` are rejected at
validation time.
"""

import ast
import inspect

import pytest

from framework.context.tool_context import clear_context
from framework.exceptions import ToolError
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.meetings import meetings_tools, transcript_summary


@pytest.fixture(autouse=True)
def _clear_tool_context():
    clear_context()
    yield
    clear_context()


def _set_calendar_user(user_id: str = canonical_test_user_id("auth0|calendar-user")) -> None:
    set_full_context_fixture(
        bearer_token="token-123",
        tenant_id="tenant-a",
        user_id=user_id,
    )


def _empty_meeting_search_response() -> dict:
    return {"searchSynclyMeetings": {"data": [], "pagination": {"total": 0}}}


def test_format_meeting_includes_all_attendees_and_statuses():
    attendees = [
        {
            "email": f"attendee-{index}@example.com",
            "name": f"Attendee {index}",
            "isInternal": False,
            "responseStatus": "accepted",
        }
        for index in range(15)
    ]
    meeting = {
        "uuid": "meeting-1",
        "name": "Customer Sync",
        "startDateTime": "2026-05-20T09:00:00+00:00",
        "endDateTime": "2026-05-20T09:30:00+00:00",
        "attendees": attendees,
    }

    formatted = meetings_tools._format_meeting(meeting)

    assert formatted["attendees_count"] == 15
    assert len(formatted["attendees"]) == 15
    assert formatted["attendees"][-1] == {
        "name": "Attendee 14",
        "email": "attendee-14@example.com",
        "internal": False,
        "responseStatus": "accepted",
    }


def test_format_meeting_preserves_meeting_purpose_for_calendar_colors():
    meeting = {
        "uuid": "meeting-1",
        "name": "Customer Sync",
        "startDateTime": "2026-05-20T09:00:00+00:00",
        "endDateTime": "2026-05-20T09:30:00+00:00",
        "customFields": {
            "meeting_purpose": {
                "value": "qbr",
                "label": "QBR",
                "color": "#2563EB",
            },
            "private_notes": {"value": "not for the calendar artifact"},
        },
    }

    formatted = meetings_tools._format_meeting(meeting)

    assert formatted["customFields"] == {
        "meeting_purpose": {
            "value": "qbr",
            "label": "QBR",
            "color": "#2563EB",
        }
    }


@pytest.mark.parametrize(
    "custom_fields",
    [
        "unexpected non-dict payload",
        {"meeting_purpose": None},
        {"meeting_purpose": "customer"},
        {"meeting_purpose": {"label": "Customer", "color": "#059669"}},
    ],
)
def test_format_meeting_ignores_malformed_meeting_purpose(custom_fields):
    meeting = {
        "uuid": "meeting-1",
        "name": "Customer Sync",
        "startDateTime": "2026-05-20T09:00:00+00:00",
        "endDateTime": "2026-05-20T09:30:00+00:00",
        "customFields": custom_fields,
    }

    formatted = meetings_tools._format_meeting(meeting)

    assert "customFields" not in formatted


def test_restore_search_context_merges_meeting_purpose_custom_field():
    purpose = {"value": "customer", "label": "Customer", "color": "#059669"}
    original_meeting_1 = {
        "uuid": "meeting-1",
        "customFields": {
            "other_field": {"value": "keep this on the raw detail row"},
        },
    }
    meetings = [
        original_meeting_1,
        {
            "uuid": "meeting-2",
            "customFields": "unexpected non-dict payload",
        },
        {
            "uuid": "meeting-3",
            "customFields": {"meeting_purpose": None},
        },
        {
            "uuid": "meeting-4",
            "accounts": [],
        },
        {
            "uuid": "meeting-5",
        },
    ]
    original_non_dict_custom_fields = meetings[1]["customFields"]

    restored = meetings_tools._restore_search_context(
        meetings,
        {
            "meeting-1": {
                "accounts": [{"accountId": "acct-1", "accountName": "Acme"}],
                "customFields": {"meeting_purpose": purpose},
            },
            "meeting-2": {"customFields": {"meeting_purpose": purpose}},
            "meeting-3": {"customFields": {"meeting_purpose": purpose}},
            "meeting-4": {"accounts": [{"accountId": "acct-2", "accountName": "Beta"}]},
            "meeting-5": {"customFields": {"meeting_purpose": purpose}},
        },
    )

    assert restored[0] is not original_meeting_1
    assert restored[0]["customFields"] is not original_meeting_1["customFields"]
    assert "accounts" not in original_meeting_1
    assert original_meeting_1["customFields"] == {"other_field": {"value": "keep this on the raw detail row"}}
    assert restored[0]["accounts"] == [{"accountId": "acct-1", "accountName": "Acme"}]
    assert restored[0]["customFields"] == {
        "meeting_purpose": purpose,
        "other_field": {"value": "keep this on the raw detail row"},
    }
    assert restored[0]["customFields"]["meeting_purpose"] is not purpose
    assert original_non_dict_custom_fields == "unexpected non-dict payload"
    assert restored[1]["customFields"] == "unexpected non-dict payload"
    assert restored[2]["customFields"] == {"meeting_purpose": None}
    assert restored[3]["accounts"] == []
    assert restored[4]["customFields"] == {"meeting_purpose": purpose}
    assert restored[4]["customFields"]["meeting_purpose"] is not purpose


def test_restore_search_context_preserves_existing_detail_meeting_purpose():
    search_purpose = {"value": "customer", "label": "Customer", "color": "#059669"}
    detail_purpose = {"value": "internal", "label": "Internal", "color": "#7C3AED"}
    meetings = [{"uuid": "meeting-1", "customFields": {"meeting_purpose": detail_purpose}}]

    restored = meetings_tools._restore_search_context(
        meetings,
        {"meeting-1": {"customFields": {"meeting_purpose": search_purpose}}},
    )

    assert restored[0]["customFields"] == {"meeting_purpose": detail_purpose}
    assert meetings[0]["customFields"] == {"meeting_purpose": detail_purpose}


def test_restore_search_context_preserves_existing_non_list_detail_accounts():
    detail_accounts = {"unexpected": "shape"}
    meetings = [{"uuid": "meeting-1", "accounts": detail_accounts}]

    restored = meetings_tools._restore_search_context(
        meetings,
        {"meeting-1": {"accounts": [{"accountId": "acct-1", "accountName": "Acme"}]}},
    )

    assert restored[0]["accounts"] == detail_accounts
    assert meetings[0]["accounts"] == detail_accounts


@pytest.mark.parametrize(
    "exception_name",
    ["TranscriptSummaryExecutionError", "TranscriptSummaryValidationError"],
)
@pytest.mark.asyncio
async def test_summarize_transcript_reason_includes_generation_error_message(monkeypatch, exception_name):
    exception_by_name = {
        "TranscriptSummaryExecutionError": transcript_summary.TranscriptSummaryExecutionError,
        "TranscriptSummaryValidationError": transcript_summary.TranscriptSummaryValidationError,
    }
    monkeypatch.setattr(meetings_tools, "redact_text", lambda value: value.replace("secret", "[REDACTED]"))

    async def fake_summarize_transcript(meeting_id: str, *, force: bool):
        assert meeting_id == "meeting-1"
        assert force is True
        raise exception_by_name[exception_name]("secret Monthly LLM budget reached for this user.")

    monkeypatch.setattr(transcript_summary, "summarize_transcript", fake_summarize_transcript)

    result = await meetings_tools._summarize_transcript_result_or_reason("meeting-1", force=True)

    assert result == {
        "meeting_id": "meeting-1",
        "has_transcript": True,
        "reason": "generation_failed",
        "error_message": "[REDACTED] Monthly LLM budget reached for this user.",
        "summary": None,
        "action_items": [],
        "risks": [],
    }


@pytest.mark.asyncio
async def test_summarize_transcript_reason_falls_back_for_empty_generation_error(monkeypatch):
    async def fake_summarize_transcript(meeting_id: str, *, force: bool):
        assert meeting_id == "meeting-1"
        assert force is True
        raise transcript_summary.TranscriptSummaryExecutionError("")

    monkeypatch.setattr(transcript_summary, "summarize_transcript", fake_summarize_transcript)

    result = await meetings_tools._summarize_transcript_result_or_reason("meeting-1", force=True)

    assert result == {
        "meeting_id": "meeting-1",
        "has_transcript": True,
        "reason": "generation_failed",
        "error_message": "Transcript summary generation failed.",
        "summary": None,
        "action_items": [],
        "risks": [],
    }


@pytest.mark.asyncio
async def test_search_meetings_defaults_calendar_wide_queries_to_current_user(monkeypatch):
    captured: dict = {}
    _set_calendar_user()

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["operation_name"] = operation_name
        captured["variables"] = variables
        captured["kwargs"] = kwargs
        return _empty_meeting_search_response()

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.search_meetings(
        start_date_time="2026-05-20T00:00:00+00:00",
        end_date_time="2026-05-21T00:00:00+00:00",
    )

    assert result == {"count": 0, "total": 0, "limit": 25, "meetings": []}
    assert captured["operation_name"] == "SearchSynclyMeetings"
    assert captured["kwargs"]["tool_name"] == "search_meetings"
    assert captured["variables"]["input"]["attendeeUserIds"] == [canonical_test_user_id("auth0|calendar-user")]


@pytest.mark.asyncio
async def test_search_meetings_resolves_self_rep_id_to_current_user(monkeypatch):
    captured: dict = {}
    _set_calendar_user(canonical_test_user_id("auth0|self-user"))

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return _empty_meeting_search_response()

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.search_meetings(rep_ids=["self"])

    assert captured["variables"]["input"]["attendeeUserIds"] == [canonical_test_user_id("auth0|self-user")]


@pytest.mark.asyncio
async def test_search_meetings_all_rep_scope_omits_attendee_user_filter(monkeypatch):
    captured: dict = {}
    _set_calendar_user()

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return _empty_meeting_search_response()

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.search_meetings(rep_ids=["all"])

    assert "attendeeUserIds" not in captured["variables"]["input"]


@pytest.mark.asyncio
async def test_search_meetings_attendee_email_defaults_to_current_user_calendar(monkeypatch):
    captured: dict = {}
    _set_calendar_user(canonical_test_user_id("auth0|attendee-filter-user"))

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["operation_name"] = operation_name
        captured["variables"] = variables
        return _empty_meeting_search_response()

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.search_meetings(attendee_email="external@example.com")

    assert result["count"] == 0
    assert captured["operation_name"] == "SearchSynclyMeetings"
    assert captured["variables"]["input"]["attendeeUserIds"] == [canonical_test_user_id("auth0|attendee-filter-user")]
    assert captured["variables"]["input"]["offset"] == 0


@pytest.mark.asyncio
async def test_search_meetings_account_scope_preserves_global_account_lookup(monkeypatch):
    captured: dict = {}
    _set_calendar_user()

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return _empty_meeting_search_response()

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.search_meetings(record_id="account-123")

    assert captured["variables"]["input"]["accountId"] == "account-123"
    assert "attendeeUserIds" not in captured["variables"]["input"]


@pytest.mark.asyncio
async def test_search_meetings_keeps_plain_search_rows_lightweight(monkeypatch):
    operations: list[str] = []
    _set_calendar_user()

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        operations.append(operation_name)
        assert operation_name == "SearchSynclyMeetings"
        assert "customFields" in query
        return {
            "searchSynclyMeetings": {
                "data": [
                    {
                        "uuid": "meeting-1",
                        "name": "Customer Sync",
                        "startDateTime": "2026-05-20T09:00:00+00:00",
                        "endDateTime": "2026-05-20T09:30:00+00:00",
                        "accounts": [{"accountId": "acct-1", "accountName": "Acme"}],
                        "customFields": {
                            "meeting_purpose": {
                                "value": "qbr",
                                "label": "QBR",
                                "color": "#2563EB",
                            },
                            "other_field": {"value": "skip me"},
                        },
                    },
                    {
                        "uuid": "meeting-2",
                        "name": "Internal Prep",
                        "startDateTime": "2026-05-20T10:00:00+00:00",
                        "endDateTime": "2026-05-20T10:30:00+00:00",
                        "accounts": [{"accountId": "acct-2", "accountName": "Beta"}],
                    },
                ],
                "pagination": {"total": 2},
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.search_meetings(name="Customer")

    assert operations == ["SearchSynclyMeetings"]
    assert result["count"] == 2
    assert result["total"] == 2
    assert [meeting["uuid"] for meeting in result["meetings"]] == ["meeting-1", "meeting-2"]
    assert result["meetings"][0]["account"] == "Acme"
    assert result["meetings"][1]["account"] == "Beta"
    assert result["meetings"][0]["customFields"] == {
        "meeting_purpose": {
            "value": "qbr",
            "label": "QBR",
            "color": "#2563EB",
        }
    }
    assert "customFields" not in result["meetings"][1]
    assert "attendees" not in result["meetings"][0]


@pytest.mark.asyncio
async def test_search_meetings_rejects_malformed_filters_before_broadening_scope():
    with pytest.raises(ToolError, match="attendee_email is required"):
        await meetings_tools.search_meetings(attendee_email="")

    with pytest.raises(ToolError, match="record_id is required"):
        await meetings_tools.search_meetings(record_id="")

    with pytest.raises(ToolError, match="record_id cannot contain surrounding whitespace"):
        await meetings_tools.search_meetings(record_id=" account-123 ")

    with pytest.raises(ToolError, match="rep_ids\\[\\] cannot contain surrounding whitespace"):
        await meetings_tools.search_meetings(rep_ids=[" self "])

    with pytest.raises(ToolError, match="meeting_uuids\\[\\] cannot contain surrounding whitespace"):
        await meetings_tools.search_meetings(meeting_uuids=[" meeting-1 "])


@pytest.mark.asyncio
async def test_check_availability_scopes_busy_blocks_to_current_user(monkeypatch):
    captured: dict = {}
    _set_calendar_user(canonical_test_user_id("auth0|availability-user"))

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["operation_name"] = operation_name
        captured["variables"] = variables
        captured["kwargs"] = kwargs
        return _empty_meeting_search_response()

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.check_availability(
        start_date_time="2026-05-20T09:00:00+00:00",
        end_date_time="2026-05-20T10:00:00+00:00",
        min_duration_minutes=30,
    )

    assert result["total_free_slots"] == 1
    assert captured["operation_name"] == "AvailabilitySearch"
    assert captured["kwargs"]["tool_name"] == "check_availability"
    assert captured["variables"]["input"]["attendeeUserIds"] == [canonical_test_user_id("auth0|availability-user")]


@pytest.mark.asyncio
async def test_check_availability_rejects_invalid_ranges_before_graphql(monkeypatch):
    _set_calendar_user(canonical_test_user_id("auth0|availability-user"))

    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for invalid ranges")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="end_date_time must be after start_date_time"):
        await meetings_tools.check_availability(
            start_date_time="2026-05-20T10:00:00+00:00",
            end_date_time="2026-05-20T09:00:00+00:00",
        )


@pytest.mark.asyncio
async def test_check_availability_rejects_unbounded_ranges_before_graphql(monkeypatch):
    _set_calendar_user(canonical_test_user_id("auth0|availability-user"))

    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for unbounded availability ranges")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="Date range cannot exceed 62 days"):
        await meetings_tools.check_availability(
            start_date_time="2026-05-01T09:00:00+00:00",
            end_date_time="2026-08-01T09:00:00+00:00",
        )


@pytest.mark.asyncio
async def test_check_availability_rejects_partial_busy_event_pages(monkeypatch):
    _set_calendar_user(canonical_test_user_id("auth0|availability-user"))

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        return {
            "searchSynclyMeetings": {
                "data": [{"startDateTime": "2026-05-20T09:00:00+00:00", "endDateTime": "2026-05-20T09:30:00+00:00"}],
                "pagination": {"total": 2},
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="too many busy events"):
        await meetings_tools.check_availability(
            start_date_time="2026-05-20T09:00:00+00:00",
            end_date_time="2026-05-20T10:00:00+00:00",
        )


@pytest.mark.asyncio
async def test_create_meeting_passes_attachments_to_graphql_input(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["operation_name"] = operation_name
        captured["variables"] = variables
        captured["kwargs"] = kwargs
        return {
            "newMeeting": {
                "meeting": {
                    "uuid": "m_1",
                    "name": "Sync",
                    "startDateTime": "2026-05-04T15:00:00+00:00",
                    "endDateTime": "2026-05-04T15:30:00+00:00",
                }
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.create_meeting(
        name="Sync",
        start_date_time="2026-05-04T15:00:00Z",
        end_date_time="2026-05-04T15:30:00Z",
        attendee_emails=["alex@example.com"],
        send_updates="externalOnly",
        attachments=[
            {"file_id": "file_abc", "name": "Q1 Plan.pdf"},
            {"file_id": "file_def", "name": "Roadmap.docx"},
        ],
    )

    assert captured["operation_name"] == "NewMeeting"
    assert captured["kwargs"]["tool_name"] == "create_meeting"
    input_payload = captured["variables"]["input"]
    assert input_payload["attachments"] == [
        {"fileId": "file_abc", "name": "Q1 Plan.pdf"},
        {"fileId": "file_def", "name": "Roadmap.docx"},
    ]
    assert result["attendeeEmails"] == ["alex@example.com"]
    assert result["sendUpdates"] == "externalOnly"
    assert result["sendUpdatesSource"] == "explicit"


@pytest.mark.asyncio
async def test_create_meeting_raises_when_graphql_returns_no_meeting(monkeypatch):
    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        return {"newMeeting": {"meeting": None}}

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="did not return a meeting"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
        )


@pytest.mark.asyncio
async def test_create_meeting_echoes_server_default_send_updates(monkeypatch):
    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        return {
            "newMeeting": {
                "meeting": {
                    "uuid": "m_1",
                    "name": "Sync",
                    "startDateTime": "2026-05-04T15:00:00+00:00",
                    "endDateTime": "2026-05-04T15:30:00+00:00",
                }
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.create_meeting(
        name="Sync",
        start_date_time="2026-05-04T15:00:00Z",
        end_date_time="2026-05-04T15:30:00Z",
    )

    assert result["attendeeEmails"] == []
    assert result["sendUpdates"] == meetings_tools.DEFAULT_CREATE_MEETING_SEND_UPDATES
    assert result["sendUpdatesSource"] == "server_default"


@pytest.mark.asyncio
async def test_search_meetings_pages_for_attendee_filters(monkeypatch):
    captured_offsets: list[int] = []
    _set_calendar_user()
    monkeypatch.setattr(meetings_tools, "MEETING_SEARCH_PAGE_SIZE", 1)

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        if operation_name == "SearchSynclyMeetings":
            offset = variables["input"].get("offset", 0)
            captured_offsets.append(offset)
            meeting_id = f"meeting-{offset + 1}"
            custom_fields = (
                {
                    "meeting_purpose": {
                        "value": "customer",
                        "label": "Customer",
                        "color": "#059669",
                    }
                }
                if meeting_id == "meeting-2"
                else {}
            )
            return {
                "searchSynclyMeetings": {
                    "data": [
                        {
                            "uuid": meeting_id,
                            "name": f"Meeting {offset + 1}",
                            "customFields": custom_fields,
                        }
                    ],
                    "pagination": {"total": 2},
                }
            }
        if operation_name == "MeetingsByUuids":
            assert "customFields" not in query
            meeting_id = variables["uuids"][0]
            attendees = (
                [{"email": "target@example.com", "name": "Target", "isInternal": False}]
                if meeting_id == "meeting-2"
                else [{"email": "other@example.com", "name": "Other", "isInternal": False}]
            )
            return {
                "meetingsByUuids": [
                    {
                        "uuid": meeting_id,
                        "name": meeting_id,
                        "startDateTime": "2026-05-20T09:00:00+00:00",
                        "endDateTime": "2026-05-20T09:30:00+00:00",
                        "customFields": {
                            "other_field": {"value": "keep out of formatted calendar payload"},
                        },
                        "attendees": attendees,
                    }
                ]
            }
        raise AssertionError(f"unexpected operation {operation_name}")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.search_meetings(attendee_email="target@example.com", limit=1)

    assert captured_offsets == [0, 1]
    assert result["count"] == 1
    assert result["total"] == 1
    assert result["has_more"] is False
    assert result["filtering"] == {
        "searched_count": 2,
        "source_total": 2,
        "scan_limit": meetings_tools.MAX_ATTENDEE_FILTER_SCAN,
        "partial": False,
    }
    assert result["meetings"][0]["uuid"] == "meeting-2"
    assert result["meetings"][0]["customFields"] == {
        "meeting_purpose": {
            "value": "customer",
            "label": "Customer",
            "color": "#059669",
        }
    }


@pytest.mark.asyncio
async def test_search_meetings_reports_partial_filter_metadata(monkeypatch):
    captured_offsets: list[int] = []
    _set_calendar_user()
    monkeypatch.setattr(meetings_tools, "MEETING_SEARCH_PAGE_SIZE", 1)

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        if operation_name == "SearchSynclyMeetings":
            offset = variables["input"].get("offset", 0)
            captured_offsets.append(offset)
            return {
                "searchSynclyMeetings": {
                    "data": [{"uuid": "meeting-1", "name": "Meeting 1"}],
                    "pagination": {"total": 2},
                }
            }
        if operation_name == "MeetingsByUuids":
            return {
                "meetingsByUuids": [
                    {
                        "uuid": "meeting-1",
                        "name": "Meeting 1",
                        "startDateTime": "2026-05-20T09:00:00+00:00",
                        "endDateTime": "2026-05-20T09:30:00+00:00",
                        "attendees": [{"email": "target@example.com", "name": "Target", "isInternal": False}],
                    }
                ]
            }
        raise AssertionError(f"unexpected operation {operation_name}")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.search_meetings(attendee_email="target@example.com", limit=1)

    assert captured_offsets == [0]
    assert result["count"] == 1
    assert result["total"] is None
    assert result["has_more"] is True
    assert result["filtering"] == {
        "searched_count": 1,
        "source_total": 2,
        "scan_limit": meetings_tools.MAX_ATTENDEE_FILTER_SCAN,
        "partial": True,
        "partial_reason": "result_limit_reached_before_source_exhausted",
    }


@pytest.mark.asyncio
async def test_search_meetings_exact_lookup_returns_attendee_response_status(monkeypatch):
    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        assert operation_name == "MeetingsByUuids"
        assert "customFields" in query
        assert variables["uuids"] == ["meeting-1", "meeting-2"]
        return {
            "meetingsByUuids": [
                {
                    "uuid": "meeting-2",
                    "name": "Internal Prep",
                    "startDateTime": "2026-05-20T10:00:00+00:00",
                    "endDateTime": "2026-05-20T10:30:00+00:00",
                    "customFields": {"meeting_purpose": {"value": "internal", "label": "Internal"}},
                    "attendees": [
                        {
                            "email": "andy@example.com",
                            "name": "Andy",
                            "isInternal": True,
                            "responseStatus": "needsAction",
                        }
                    ],
                },
                {
                    "uuid": "meeting-1",
                    "name": "Customer Sync",
                    "startDateTime": "2026-05-20T09:00:00+00:00",
                    "endDateTime": "2026-05-20T09:30:00+00:00",
                    "customFields": {
                        "meeting_purpose": {
                            "value": "customer",
                            "label": "Customer",
                            "color": "#059669",
                        }
                    },
                    "attendees": [
                        {
                            "email": "justin@example.com",
                            "name": "Justin",
                            "isInternal": False,
                            "responseStatus": "accepted",
                        }
                    ],
                },
            ]
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.search_meetings(meeting_uuids=["meeting-1", "meeting-2"])

    assert result["count"] == 2
    assert [meeting["uuid"] for meeting in result["meetings"]] == ["meeting-1", "meeting-2"]
    assert result["meetings"][0]["customFields"] == {
        "meeting_purpose": {
            "value": "customer",
            "label": "Customer",
            "color": "#059669",
        }
    }
    assert result["meetings"][1]["customFields"] == {
        "meeting_purpose": {
            "value": "internal",
            "label": "Internal",
        }
    }
    assert result["meetings"][0]["attendees"] == [
        {
            "name": "Justin",
            "email": "justin@example.com",
            "internal": False,
            "responseStatus": "accepted",
        }
    ]


@pytest.mark.asyncio
async def test_search_meetings_attendee_status_filter_matches_same_attendee_and_surfaces_status(monkeypatch):
    attendees = [
        {
            "email": f"other-{index}@example.com",
            "name": f"Other {index}",
            "isInternal": False,
            "responseStatus": "accepted",
        }
        for index in range(9)
    ]
    attendees.append(
        {
            "email": "justin@example.com",
            "name": "Justin",
            "isInternal": False,
            "responseStatus": "needsAction",
        }
    )

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        assert operation_name == "MeetingsByUuids"
        return {
            "meetingsByUuids": [
                {
                    "uuid": "meeting-1",
                    "name": "Customer Sync",
                    "startDateTime": "2026-05-20T09:00:00+00:00",
                    "endDateTime": "2026-05-20T09:30:00+00:00",
                    "attendees": attendees,
                }
            ]
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    accepted_result = await meetings_tools.search_meetings(
        meeting_uuids=["meeting-1"],
        attendee_email="justin@example.com",
        response_status="accepted",
    )
    needs_action_result = await meetings_tools.search_meetings(
        meeting_uuids=["meeting-1"],
        attendee_email="justin@example.com",
        response_status="needsAction",
    )

    assert accepted_result == {"count": 0, "meetings": []}
    assert needs_action_result["count"] == 1
    displayed_attendees = needs_action_result["meetings"][0]["attendees"]
    assert displayed_attendees[0] == {
        "name": "Other 0",
        "email": "other-0@example.com",
        "internal": False,
        "responseStatus": "accepted",
    }
    assert len(displayed_attendees) == 10
    assert displayed_attendees[-1] == {
        "name": "Justin",
        "email": "justin@example.com",
        "internal": False,
        "responseStatus": "needsAction",
    }


@pytest.mark.asyncio
async def test_create_meeting_rejects_blank_title_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for invalid meeting title")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="name is required"):
        await meetings_tools.create_meeting(
            name=" ",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
        )


@pytest.mark.asyncio
async def test_create_meeting_rejects_duplicate_attendee_emails(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for duplicate attendees")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="duplicate email address"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
            attendee_emails=["Alex@Example.com", "alex@example.com"],
        )


@pytest.mark.asyncio
async def test_create_meeting_preserves_attendee_email_values(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return {
            "newMeeting": {
                "meeting": {
                    "uuid": "m_2",
                    "name": "Sync",
                    "startDateTime": "2026-05-04T15:00:00+00:00",
                    "endDateTime": "2026-05-04T15:30:00+00:00",
                }
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.create_meeting(
        name="Sync",
        start_date_time="2026-05-04T15:00:00Z",
        end_date_time="2026-05-04T15:30:00Z",
        attendee_emails=["Alex@Example.com", "SAM@example.com"],
    )

    assert captured["variables"]["input"]["attendeeEmails"] == ["Alex@Example.com", "SAM@example.com"]


@pytest.mark.asyncio
async def test_create_meeting_rejects_invalid_attendee_email_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for invalid attendees")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="invalid email"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
            attendee_emails=["not-an-email"],
        )

    with pytest.raises(Exception, match="surrounding whitespace"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
            attendee_emails=[" alex@example.com "],
        )


@pytest.mark.asyncio
async def test_create_meeting_rejects_malformed_attachments(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for malformed attachments")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="attachments\\[1\\].file_id must be a string"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
            attachments=[
                {"file_id": "file_ok", "name": "Real.pdf"},
                {"name": "no-file-id.pdf"},
            ],
        )

    with pytest.raises(ToolError, match="attachments\\[0\\] must be an object"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
            attachments=["not-a-dict"],
        )

    with pytest.raises(ToolError, match="attachments\\[0\\] contains unsupported fields: fileId"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
            attachments=[{"file_id": "file_ok", "fileId": "file_camelcase"}],
        )

    with pytest.raises(ToolError, match="attachments\\[0\\].name must be a non-empty string"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
            attachments=[{"file_id": "file_ok", "name": " Real.pdf "}],
        )


@pytest.mark.asyncio
async def test_create_meeting_maps_valid_attachment_models(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return {
            "newMeeting": {
                "meeting": {
                    "uuid": "m_2",
                    "name": "Sync",
                    "startDateTime": "2026-05-04T15:00:00+00:00",
                    "endDateTime": "2026-05-04T15:30:00+00:00",
                }
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.create_meeting(
        name="Sync",
        start_date_time="2026-05-04T15:00:00Z",
        end_date_time="2026-05-04T15:30:00Z",
        attachments=[
            {"file_id": "file_ok", "name": "Real.pdf"},
            {"file_id": "file_ok2"},  # name optional
        ],
    )

    input_payload = captured["variables"]["input"]
    assert input_payload["attachments"] == [
        {"fileId": "file_ok", "name": "Real.pdf"},
        {"fileId": "file_ok2", "name": None},
    ]


@pytest.mark.asyncio
async def test_create_meeting_omits_attachments_when_none(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return {
            "newMeeting": {
                "meeting": {
                    "uuid": "m_3",
                    "name": "Sync",
                    "startDateTime": "2026-05-04T15:00:00+00:00",
                    "endDateTime": "2026-05-04T15:30:00+00:00",
                }
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.create_meeting(
        name="Sync",
        start_date_time="2026-05-04T15:00:00Z",
        end_date_time="2026-05-04T15:30:00Z",
    )

    assert "attachments" not in captured["variables"]["input"]


@pytest.mark.asyncio
async def test_create_meeting_omits_attachments_when_empty_list(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return {
            "newMeeting": {
                "meeting": {
                    "uuid": "m_4",
                    "name": "Sync",
                    "startDateTime": "2026-05-04T15:00:00+00:00",
                    "endDateTime": "2026-05-04T15:30:00+00:00",
                }
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.create_meeting(
        name="Sync",
        start_date_time="2026-05-04T15:00:00Z",
        end_date_time="2026-05-04T15:30:00Z",
        attachments=[],
    )

    assert "attachments" not in captured["variables"]["input"]


@pytest.mark.asyncio
async def test_update_meeting_resolves_add_remove_attendees_with_validation(monkeypatch):
    calls: list[tuple[str, dict]] = []

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        calls.append((operation_name, variables))
        if operation_name == "MeetingDetail":
            return {
                "meeting": {
                    "uuid": "meeting-1",
                    "attendees": [
                        {"email": "Current@Example.com"},
                        {"email": "drop@example.com"},
                    ],
                }
            }
        if operation_name == "UpdateMeeting":
            return {
                "updateMeeting": {
                    "success": True,
                    "meeting": {
                        "uuid": "meeting-1",
                        "name": "Sync",
                        "startDateTime": "2026-05-20T09:00:00+00:00",
                        "endDateTime": "2026-05-20T09:30:00+00:00",
                    },
                }
            }
        raise AssertionError(f"unexpected operation {operation_name}")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    await meetings_tools.update_meeting(
        meeting_uuid="meeting-1",
        add_attendee_emails=["New@Example.com", "current@example.com"],
        remove_attendee_emails=["drop@example.com"],
    )

    update_input = calls[-1][1]["input"]
    assert update_input["meetingUuid"] == "meeting-1"
    assert update_input["attendeeEmails"] == ["Current@Example.com", "New@Example.com"]


@pytest.mark.asyncio
async def test_update_meeting_rejects_invalid_attendee_email_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for invalid attendees")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="invalid email"):
        await meetings_tools.update_meeting(
            meeting_uuid="meeting-1",
            attendee_emails=["not-an-email"],
        )


@pytest.mark.asyncio
async def test_update_meeting_rejects_empty_attendee_replace_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for empty attendee replacement")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="Use add_attendee_emails/remove_attendee_emails"):
        await meetings_tools.update_meeting(
            meeting_uuid="meeting-1",
            attendee_emails=[],
        )


@pytest.mark.asyncio
async def test_manage_recording_bot_rejects_unknown_action():
    with pytest.raises(ToolError, match="action must be 'schedule' or 'remove'"):
        await meetings_tools.manage_recording_bot("meeting-1", "destroy")


@pytest.mark.asyncio
async def test_get_transcript_bounds_large_text_and_reports_metadata(monkeypatch):
    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        return {
            "meeting": {
                "uuid": "meeting-1",
                "transcripts": [
                    {
                        "raw": "x" * (meetings_tools.MAX_TRANSCRIPT_TEXT_CHARS + 10),
                        "participantNames": ["Alex"],
                    }
                ],
            }
        }

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    async def fake_fetch_users():
        return []

    monkeypatch.setattr(meetings_tools, "fetch_users", fake_fetch_users)

    result = await meetings_tools.get_transcript("meeting-1")

    assert len(result["text"]) == meetings_tools.MAX_TRANSCRIPT_TEXT_CHARS
    assert result["text_char_count"] == meetings_tools.MAX_TRANSCRIPT_TEXT_CHARS + 10
    assert result["text_truncated"] is True
    assert result["text_char_limit"] == meetings_tools.MAX_TRANSCRIPT_TEXT_CHARS


@pytest.mark.asyncio
async def test_edit_meeting_purpose_rejects_ambiguous_selector_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for ambiguous purpose selectors")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="not both"):
        await meetings_tools.edit_meeting_purpose(
            meeting_uuid="meeting-1",
            purpose_name="Demo",
            purpose_uuid="purpose-1",
        )


@pytest.mark.asyncio
async def test_edit_meeting_purpose_accepts_null_outbox_and_omits_writeback(monkeypatch):
    async def fake_get_meeting_purpose_field_mapping(*, tool_name):
        return "field-1", [{"value": "purpose-demo", "label": "Demo", "color": "#22c55e"}]

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        assert operation_name == "UpsertFieldObjectValue"
        assert variables["input"] == {
            "fieldUuid": "field-1",
            "objectType": "meetings",
            "objectUuid": "meeting-1",
            "value": "purpose-demo",
        }
        return {"upsertFieldObjectValue": {"success": True, "outbox": None}}

    monkeypatch.setattr(meetings_tools, "_get_meeting_purpose_field_mapping", fake_get_meeting_purpose_field_mapping)
    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    result = await meetings_tools.edit_meeting_purpose(meeting_uuid="meeting-1", purpose_name="Demo")

    assert result == {
        "success": True,
        "meeting": {
            "uuid": "meeting-1",
            "purpose": {
                "uuid": "purpose-demo",
                "name": "Demo",
                "color": "#22c55e",
            },
        },
    }


def test_resolve_meeting_purpose_value_rejects_partial_or_padded_matches():
    options = [
        {"value": "purpose-demo", "label": "Demo", "color": None},
        {"value": "purpose-demo-follow-up", "label": "Demo Follow-up", "color": None},
    ]

    with pytest.raises(ToolError, match="No purpose matching"):
        meetings_tools._resolve_meeting_purpose_value(
            purpose_name="dem",
            purpose_uuid=None,
            options=options,
            tool_name="edit_meeting_purpose",
        )

    with pytest.raises(ToolError, match="surrounding whitespace"):
        meetings_tools._resolve_meeting_purpose_value(
            purpose_name=None,
            purpose_uuid=" purpose-demo ",
            options=options,
            tool_name="edit_meeting_purpose",
        )


@pytest.mark.asyncio
async def test_create_meeting_rejects_naive_datetimes_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for naive datetimes")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="timezone offset or Z"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time="2026-05-04T15:00:00",
            end_date_time="2026-05-04T15:30:00Z",
        )

    with pytest.raises(ToolError, match="surrounding whitespace"):
        await meetings_tools.create_meeting(
            name="Sync",
            start_date_time=" 2026-05-04T15:00:00Z",
            end_date_time="2026-05-04T15:30:00Z",
        )


@pytest.mark.asyncio
async def test_search_transcripts_bounds_limit_and_days_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for invalid transcript search bounds")

    monkeypatch.setattr(meetings_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(Exception, match="limit must be between 1 and 50"):
        await meetings_tools.search_transcripts("pricing", limit=0)

    with pytest.raises(Exception, match="days must be between 1 and 365"):
        await meetings_tools.search_transcripts("pricing", days=366)


def _schema_for(tool_func):
    return tool_func.get().input_schema_openai


def _schema_branch(schema: dict, field_name: str, schema_type: str) -> dict:
    field = schema["properties"][field_name]
    if field.get("type") == schema_type:
        return field
    for branch in field.get("anyOf", []):
        if isinstance(branch, dict) and branch.get("type") == schema_type:
            return branch
    raise AssertionError(f"No {schema_type} schema branch found for {field_name}: {field}")


def _tool_agent_keyword_value(function_name: str) -> ast.AST:
    module = ast.parse(inspect.getsource(meetings_tools))
    for node in module.body:
        if not isinstance(node, ast.AsyncFunctionDef) or node.name != function_name:
            continue
        for decorator in node.decorator_list:
            if not isinstance(decorator, ast.Call):
                continue
            decorator_name = decorator.func.id if isinstance(decorator.func, ast.Name) else None
            if decorator_name != "tool":
                continue
            for keyword in decorator.keywords:
                if keyword.arg == "agent":
                    return keyword.value
    raise AssertionError(f"No @tool(agent=...) decorator found for {function_name}")


def test_meeting_tool_schemas_advertise_bounds_and_enums():
    search_schema = _schema_for(meetings_tools.search_meetings)
    assert search_schema["properties"]["limit"]["minimum"] == 1
    assert search_schema["properties"]["limit"]["maximum"] == 100
    meeting_uuid_schema = _schema_branch(search_schema, "meeting_uuids", "array")
    assert meeting_uuid_schema["minItems"] == 1
    assert meeting_uuid_schema["maxItems"] == meetings_tools.MAX_MEETING_UUIDS
    attendee_email_schema = _schema_branch(search_schema, "attendee_email", "string")
    assert attendee_email_schema["pattern"] == meetings_tools.EMAIL_PATTERN

    availability_schema = _schema_for(meetings_tools.check_availability)
    assert availability_schema["properties"]["min_duration_minutes"]["minimum"] == 1
    assert availability_schema["properties"]["min_duration_minutes"]["maximum"] == 480

    transcript_schema = _schema_for(meetings_tools.search_transcripts)
    assert transcript_schema["properties"]["limit"]["minimum"] == 1
    assert transcript_schema["properties"]["limit"]["maximum"] == 50
    assert transcript_schema["properties"]["days"]["minimum"] == 1
    assert transcript_schema["properties"]["days"]["maximum"] == 365

    update_schema = _schema_for(meetings_tools.update_meeting)
    assert update_schema["properties"]["scope"]["anyOf"][0]["enum"] == ["INSTANCE", "SERIES"]
    assert update_schema["properties"]["send_updates"]["anyOf"][0]["enum"] == ["all", "externalOnly", "none"]
    attendee_list_schema = _schema_branch(update_schema, "add_attendee_emails", "array")
    assert attendee_list_schema["minItems"] == 1
    assert attendee_list_schema["maxItems"] == meetings_tools.MAX_ATTENDEE_EMAILS
    assert attendee_list_schema["items"]["pattern"] == meetings_tools.EMAIL_PATTERN
    attendee_replace_schema = _schema_branch(update_schema, "attendee_emails", "array")
    assert attendee_replace_schema["minItems"] == 1

    create_schema = _schema_for(meetings_tools.create_meeting)
    create_attendee_schema = _schema_branch(create_schema, "attendee_emails", "array")
    assert create_attendee_schema["minItems"] == 1
    attachments_schema = _schema_branch(create_schema, "attachments", "array")
    assert attachments_schema["maxItems"] == meetings_tools.MAX_MEETING_ATTACHMENTS
    assert attachments_schema["items"]["additionalProperties"] is False
    assert attachments_schema["items"]["required"] == ["file_id"]
    assert attachments_schema["items"]["properties"]["file_id"]["minLength"] == 1
    assert attachments_schema["items"]["properties"]["name"]["anyOf"][0]["minLength"] == 1


def test_create_meeting_remains_main_agent_only_for_approval_flow():
    agent_value = _tool_agent_keyword_value("create_meeting")

    assert isinstance(agent_value, ast.List), f"expected list literal, got {type(agent_value).__name__}"
    names = [elt.value for elt in agent_value.elts if isinstance(elt, ast.Constant)]
    assert names == ["MainAgent"]
