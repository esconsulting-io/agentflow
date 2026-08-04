from unittest.mock import AsyncMock

import pytest

from tools.emails import emails_tools
from tools.records import entity_information_tools as entity_tools


@pytest.mark.asyncio
async def test_contact_engagement_uses_structured_participant_filters_and_scopes_meetings(monkeypatch):
    calls: list[tuple[str, dict]] = []

    async def fake_execute_graphql(operation, _query, variables, *, tool_name):
        calls.append((operation, variables))
        assert tool_name == "test_tool"

        if operation == "SearchSynclyEmails":
            email_input = variables["input"]
            if "senderEmails" in email_input:
                return {
                    "searchSynclyEmails": {
                        "data": [
                            {
                                "emailId": "email-sent",
                                "messageTimestamp": "2026-05-02T10:00:00Z",
                                "subject": "Sent",
                            }
                        ],
                        "pagination": {"total": 1},
                    }
                }
            if "recipientEmails" in email_input:
                return {
                    "searchSynclyEmails": {
                        "data": [
                            {
                                "emailId": "email-received",
                                "messageTimestamp": "2026-05-03T10:00:00Z",
                                "subject": "Received",
                            },
                            {
                                "emailId": "email-sent",
                                "messageTimestamp": "2026-05-02T10:00:00Z",
                                "subject": "Sent duplicate",
                            },
                        ],
                        "pagination": {"total": 2},
                    }
                }
            raise AssertionError(f"unexpected email input: {email_input}")

        if operation == "SearchSynclyMeetings":
            return {
                "searchSynclyMeetings": {
                    "data": [
                        {"uuid": "meeting-contact", "name": "Contact meeting"},
                        {"uuid": "meeting-other", "name": "Other meeting"},
                    ],
                    "pagination": {"total": 2},
                }
            }

        if operation == "MeetingsByUuids":
            return {
                "meetingsByUuids": [
                    {
                        "uuid": "meeting-contact",
                        "attendees": [{"email": "Ada@Example.com", "name": "Ada"}],
                    },
                    {
                        "uuid": "meeting-other",
                        "attendees": [{"email": "someone@example.com", "name": "Someone"}],
                    },
                ]
            }

        raise AssertionError(f"unexpected operation: {operation}")

    monkeypatch.setattr(entity_tools, "execute_graphql", fake_execute_graphql)

    result = await entity_tools._fetch_engagement(
        account_id="acct-1",
        contact_email="Ada@Example.com",
        tool_name="test_tool",
    )

    email_inputs = [variables["input"] for operation, variables in calls if operation == "SearchSynclyEmails"]
    assert email_inputs == [
        {
            "sorting": {"field": "messageTimestamp", "order": "desc"},
            "limit": 10,
            "offset": 0,
            "days": 30,
            "accountId": "acct-1",
            "senderEmails": ["ada@example.com"],
        },
        {
            "sorting": {"field": "messageTimestamp", "order": "desc"},
            "limit": 10,
            "offset": 0,
            "days": 30,
            "accountId": "acct-1",
            "recipientEmails": ["ada@example.com"],
        },
    ]

    meeting_input = next(variables["input"] for operation, variables in calls if operation == "SearchSynclyMeetings")
    assert meeting_input["accountId"] == "acct-1"
    assert meeting_input["limit"] == 25
    assert meeting_input["filters"][0]["range"]["startDateTime"]["gte"]

    assert [email["emailId"] for email in result["emails"]] == ["email-received", "email-sent"]
    assert result["email_total_last_30d"] == 3
    assert [meeting["uuid"] for meeting in result["meetings"]] == ["meeting-contact"]
    assert result["meeting_total_last_30d"] == 1


@pytest.mark.asyncio
async def test_contact_engagement_fetches_meetings_without_account_id(monkeypatch):
    calls: list[tuple[str, dict]] = []

    async def fake_execute_graphql(operation, _query, variables, *, tool_name):
        calls.append((operation, variables))
        assert tool_name == "test_tool"

        if operation == "SearchSynclyEmails":
            return {"searchSynclyEmails": {"data": [], "pagination": {"total": 0}}}

        if operation == "SearchSynclyMeetings":
            meeting_input = variables["input"]
            assert "accountId" not in meeting_input
            assert meeting_input["limit"] == 25
            assert meeting_input["filters"][0]["range"]["startDateTime"]["gte"]
            return {
                "searchSynclyMeetings": {
                    "data": [
                        {"uuid": "meeting-contact", "name": "Contact meeting"},
                        {"uuid": "meeting-other", "name": "Other meeting"},
                    ],
                    "pagination": {"total": 2},
                }
            }

        if operation == "MeetingsByUuids":
            assert variables == {"uuids": ["meeting-contact", "meeting-other"]}
            return {
                "meetingsByUuids": [
                    {
                        "uuid": "meeting-contact",
                        "attendees": [{"email": "ada@example.com", "name": "Ada"}],
                    },
                    {
                        "uuid": "meeting-other",
                        "attendees": [{"email": "someone@example.com", "name": "Someone"}],
                    },
                ]
            }

        raise AssertionError(f"unexpected operation: {operation}")

    monkeypatch.setattr(entity_tools, "execute_graphql", fake_execute_graphql)

    result = await entity_tools._fetch_engagement(
        account_id=None,
        contact_email="ada@example.com",
        tool_name="test_tool",
    )

    assert [operation for operation, _variables in calls].count("SearchSynclyMeetings") == 1
    assert [meeting["uuid"] for meeting in result["meetings"]] == ["meeting-contact"]
    assert result["meeting_total_last_30d"] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("tool_func", "padded_id", "field_name"),
    [
        (entity_tools.get_contact_information, " contact-1 ", "contact_id"),
        (entity_tools.get_account_information, " acct-1 ", "account_id"),
        (entity_tools.get_opportunity_information, " opp-1 ", "opportunity_id"),
    ],
)
async def test_entity_information_tools_reject_padded_ids_before_graphql(
    monkeypatch,
    tool_func,
    padded_id: str,
    field_name: str,
):
    execute_graphql = AsyncMock(side_effect=AssertionError("GraphQL should not run for padded entity IDs"))
    monkeypatch.setattr(entity_tools, "execute_graphql", execute_graphql)

    with pytest.raises(entity_tools.ToolError, match=f"{field_name} cannot contain surrounding whitespace"):
        await tool_func(padded_id)

    execute_graphql.assert_not_awaited()


@pytest.mark.asyncio
async def test_get_contact_information_degrades_enrichment_failures_and_redacts_warnings(monkeypatch):
    async def fake_execute_graphql(operation, _query, variables, *, tool_name):
        assert tool_name == "get_contact_information"
        if operation == "GetSynclyContact":
            assert variables == {"contactId": "contact-1"}
            return {
                "synclyContact": {
                    "contactId": "contact-1",
                    "accountId": "acct-1",
                    "email": "ada@example.com",
                    "customFieldsById": {},
                }
            }
        if operation == "GetSynclyAccount":
            raise RuntimeError("authorization: Bearer secret-account-token")
        raise AssertionError(f"unexpected operation: {operation}")

    async def fake_fetch_engagement(**_kwargs):
        raise RuntimeError("api_key=secret-engagement-key")

    monkeypatch.setattr(entity_tools, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(entity_tools, "_fetch_engagement", fake_fetch_engagement)

    result = await entity_tools.get_contact_information("contact-1")

    assert result["contact"]["id"] == "contact-1"
    assert result["account"] is None
    assert result["engagement"] is None
    assert len(result["warnings"]) == 2
    assert all("secret-" not in warning for warning in result["warnings"])
    assert all("[REDACTED]" in warning for warning in result["warnings"])


@pytest.mark.asyncio
async def test_get_opportunity_information_degrades_related_contact_failures(monkeypatch):
    async def fake_execute_graphql(operation, _query, variables, *, tool_name):
        assert tool_name == "get_opportunity_information"
        if operation == "GetSynclyOpportunity":
            assert variables == {"opportunityId": "opp-1"}
            return {
                "synclyOpportunity": {
                    "opportunityId": "opp-1",
                    "accountId": "acct-1",
                    "customFieldsById": {},
                }
            }
        if operation == "GetSynclyAccount":
            return {
                "synclyAccount": {
                    "accountId": "acct-1",
                    "accountName": "Example",
                    "customFieldsById": {},
                }
            }
        if operation == "SearchSynclyContacts":
            raise RuntimeError("password=contact-secret")
        raise AssertionError(f"unexpected operation: {operation}")

    async def fake_fetch_engagement(**_kwargs):
        return {"emails": [], "meetings": []}

    monkeypatch.setattr(entity_tools, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(entity_tools, "_fetch_engagement", fake_fetch_engagement)

    result = await entity_tools.get_opportunity_information("opp-1")

    assert result["opportunity"]["id"] == "opp-1"
    assert result["account"]["name"] == "Example"
    assert result["contacts"] == []
    assert result["engagement"] == {"emails": [], "meetings": []}
    assert result["warnings"] == ["contacts query failed: password=[REDACTED]"]


@pytest.mark.asyncio
async def test_get_contact_information_compacts_record_keys_and_omits_source_record_by_default(monkeypatch):
    async def fake_execute_graphql(operation, _query, variables, *, tool_name):
        assert tool_name == "get_contact_information"
        if operation == "GetSynclyContact":
            assert variables == {"contactId": "contact-1"}
            return {
                "synclyContact": {
                    "contactId": "contact-1",
                    "firstName": "Ada",
                    "lastName": "Lovelace",
                    "accountId": "acct-1",
                    "sourceRecord": {"raw": "large"},
                    "customFields": {"persona": {"value": "Champion"}},
                    "customFieldsById": {
                        "field-persona": {
                            "fieldId": "field-persona",
                            "name": "persona",
                            "value": "Champion",
                        }
                    },
                    "metrics": {"engagement": 42},
                }
            }
        if operation == "GetSynclyAccount":
            return {
                "synclyAccount": {
                    "accountId": "acct-1",
                    "accountName": "Example",
                    "sourceRecord": {"raw": "x"},
                    "customFieldsById": {},
                }
            }
        raise AssertionError(f"unexpected operation: {operation}")

    async def fake_fetch_engagement(**_kwargs):
        return {"emails": [], "meetings": []}

    monkeypatch.setattr(entity_tools, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(entity_tools, "_fetch_engagement", fake_fetch_engagement)

    result = await entity_tools.get_contact_information("contact-1")

    contact = result["contact"]
    assert contact["id"] == "contact-1"
    assert contact["first_name"] == "Ada"
    assert contact["field_values"]["persona"] == "Champion"
    assert contact["field_values_by_id"] == {"field-persona": "Champion"}
    assert contact["field_ids_by_name"] == {"persona": ["field-persona"]}
    assert "sourceRecord" not in contact
    assert "source_record" not in contact

    account = result["account"]
    assert account["id"] == "acct-1"
    assert account["name"] == "Example"


@pytest.mark.asyncio
async def test_get_account_information_engagement_email_id_opens_get_email(monkeypatch):
    async def fake_entity_graphql(operation, _query, variables, *, tool_name):
        assert tool_name == "get_account_information"
        if operation == "GetSynclyAccount":
            return {
                "synclyAccount": {
                    "accountId": "acct-1",
                    "accountName": "Example",
                    "customFieldsById": {},
                }
            }
        if operation == "SearchSynclyContacts":
            return {"searchSynclyContacts": {"data": [], "pagination": {"total": 0}}}
        if operation == "SearchSynclyOpportunities":
            return {"searchSynclyOpportunities": {"data": [], "pagination": {"total": 0}}}
        if operation == "SearchSynclyEmails":
            return {
                "searchSynclyEmails": {
                    "data": [
                        {
                            "emailId": "email-1",
                            "messageId": "provider-1",
                            "threadId": "thread-1",
                            "subject": "Renewal",
                            "messageTimestamp": "2026-05-03T10:00:00Z",
                        }
                    ],
                    "pagination": {"total": 1},
                }
            }
        if operation == "SearchSynclyMeetings":
            return {"searchSynclyMeetings": {"data": [], "pagination": {"total": 0}}}
        raise AssertionError(f"unexpected operation: {operation}")

    captured_email_id: dict[str, str] = {}

    async def fake_email_graphql(operation, _query, variables, *, tool_name):
        assert operation == "SearchEmailById"
        assert tool_name == "get_email"
        captured_email_id["value"] = variables["input"]["filters"]["ids"]["values"][0]
        return {
            "searchSynclyEmails": {
                "data": [
                    {
                        "emailId": captured_email_id["value"],
                        "messageId": "provider-1",
                        "threadId": "thread-1",
                        "subject": "Renewal",
                    }
                ]
            }
        }

    monkeypatch.setattr(entity_tools, "execute_graphql", fake_entity_graphql)
    monkeypatch.setattr(emails_tools, "execute_graphql", fake_email_graphql)

    account_result = await entity_tools.get_account_information("acct-1")
    email_id = account_result["engagement"]["emails"][0]["email_id"]
    email_result = await emails_tools.get_email(email_id=email_id)

    assert email_id == "email-1"
    assert captured_email_id["value"] == "email-1"
    assert email_result["email"]["email_id"] == "email-1"
