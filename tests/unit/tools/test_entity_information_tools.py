import pytest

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
                                "hashedEmailId": "email-sent",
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
                                "hashedEmailId": "email-received",
                                "messageTimestamp": "2026-05-03T10:00:00Z",
                                "subject": "Received",
                            },
                            {
                                "hashedEmailId": "email-sent",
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

    assert [email["hashedEmailId"] for email in result["emails"]] == ["email-received", "email-sent"]
    assert result["email_total_last_30d"] == 3
    assert [meeting["uuid"] for meeting in result["meetings"]] == ["meeting-contact"]
    assert result["meeting_total_last_30d"] == 1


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

    assert result["contact"]["contactId"] == "contact-1"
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
            return {"synclyOpportunity": {"opportunityId": "opp-1", "accountId": "acct-1"}}
        if operation == "GetSynclyAccount":
            return {"synclyAccount": {"accountId": "acct-1", "accountName": "Example"}}
        if operation == "SearchSynclyContacts":
            raise RuntimeError("password=contact-secret")
        raise AssertionError(f"unexpected operation: {operation}")

    async def fake_fetch_engagement(**_kwargs):
        return {"emails": [], "meetings": []}

    monkeypatch.setattr(entity_tools, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(entity_tools, "_fetch_engagement", fake_fetch_engagement)

    result = await entity_tools.get_opportunity_information("opp-1")

    assert result["opportunity"]["opportunityId"] == "opp-1"
    assert result["account"]["accountName"] == "Example"
    assert result["contacts"] == []
    assert result["engagement"] == {"emails": [], "meetings": []}
    assert result["warnings"] == ["contacts query failed: password=[REDACTED]"]
