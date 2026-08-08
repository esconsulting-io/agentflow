import pytest

from content_packs.syncly.entity_resolvers import emails, meetings
from framework.exceptions import ToolError
from framework.prompts.utils import xml_attr

pytestmark = pytest.mark.unit


def test_resolver_xml_attr_normalizes_newlines_and_escapes_values():
    assert xml_attr('Q1 Review\nBudget & "Pipeline"') == "Q1 Review Budget &amp; &quot;Pipeline&quot;"


@pytest.mark.asyncio
async def test_email_entity_resolver_includes_body_excerpt(monkeypatch):
    async def fake_execute_graphql(op_name, query, variables=None, tool_name=None):
        assert tool_name == "email_entity_resolver"
        assert op_name == "ResolveMentionEmail"
        assert "hashedEmailId" not in query
        assert variables["input"]["filters"]["ids"]["values"] == ["hashed-email-1"]
        return {
            "searchSynclyEmails": {
                "data": [
                    {
                        "emailId": "email-1",
                        "hashedEmailId": "hashed-email-1",
                        "messageId": "provider-message-1",
                        "headers": [
                            {"name": "Message-ID", "value": "<rfc-message-1@example.com>"},
                            {"name": "References", "value": "<root@example.com>"},
                        ],
                        "subject": "Discovery follow-up",
                        "direction": "INBOUND",
                        "messageTimestamp": "2026-05-01T15:00:00Z",
                        "threadId": "thread-1",
                        "bodyS3Key": "body/key",
                        "body": "<p>Hello Lisa, thanks for the discovery call.</p>",
                        "from": [{"name": "Lisa Patel", "email": "lisa@example.com"}],
                        "to": [{"email": "ae@example.com"}],
                        "accounts": [{"accountId": "acct-1", "accountName": "Acme"}],
                    }
                ]
            }
        }

    monkeypatch.setattr(emails, "execute_graphql", fake_execute_graphql)

    result = await emails.resolve_email_entities(
        [{"ref_system": "emails", "ref_type": "email", "ref_id": "hashed-email-1", "label": "Discovery follow-up"}]
    )

    assert result == [
        {
            "system": "emails",
            "type": "email",
            "ref_id": "hashed-email-1",
            "id": "email-1",
            "name": "Discovery follow-up",
            "content": result[0]["content"],
        }
    ]
    assert "<email_context" in result[0]["content"]
    assert '<email_context id="email-1"' in result[0]["content"]
    assert "Provider message ID: provider-message-1" in result[0]["content"]
    assert "RFC Message-ID: <rfc-message-1@example.com>" in result[0]["content"]
    assert "References: <root@example.com>" in result[0]["content"]
    assert "Lisa Patel <lisa@example.com>" in result[0]["content"]
    assert "Hello Lisa, thanks for the discovery call." in result[0]["content"]


@pytest.mark.asyncio
async def test_email_thread_entity_resolver_formats_thread(monkeypatch):
    async def fake_execute_graphql(op_name, query, variables=None, tool_name=None):
        assert tool_name == "email_entity_resolver"
        assert op_name == "ResolveMentionEmailThread"
        assert "hashedEmailId" not in query
        assert variables["input"]["filters"]["threadId"]["values"] == ["thread-1"]
        assert variables["input"]["sorting"] == {"field": "messageTimestamp", "order": "asc"}
        return {
            "searchSynclyEmails": {
                "data": [
                    {
                        "emailId": "email-1",
                        "hashedEmailId": "hashed-email-1",
                        "messageId": "provider-message-1",
                        "headers": [
                            {"name": "Message-ID", "value": "<rfc-message-1@example.com>"},
                            {"name": "References", "value": "<root@example.com>"},
                        ],
                        "subject": "Discovery follow-up",
                        "direction": "OUTBOUND",
                        "messageTimestamp": "2026-05-01T15:00:00Z",
                        "threadId": "thread-1",
                        "bodyS3Key": "body/key",
                        "body": "<p>Thread body</p>",
                        "from": [{"email": "ae@example.com"}],
                    }
                ],
                "pagination": {"total": 1},
            }
        }

    monkeypatch.setattr(emails, "execute_graphql", fake_execute_graphql)

    result = await emails.resolve_email_entities(
        [{"ref_system": "emails", "ref_type": "email_thread", "ref_id": "thread-1", "label": "Discovery follow-up"}]
    )

    assert len(result) == 1
    assert result[0]["type"] == "email_thread"
    assert "<email_thread_context" in result[0]["content"]
    assert "Total emails in thread: 1" in result[0]["content"]
    assert "Email ID: email-1" in result[0]["content"]
    assert "Provider message ID: provider-message-1" in result[0]["content"]
    assert "RFC Message-ID: <rfc-message-1@example.com>" in result[0]["content"]
    assert "References: <root@example.com>" in result[0]["content"]
    assert "Thread body" in result[0]["content"]


@pytest.mark.asyncio
async def test_email_thread_entity_resolver_falls_back_when_body_fetch_fails(monkeypatch):
    async def fake_execute_graphql(op_name, query, variables=None, tool_name=None):
        assert tool_name == "email_entity_resolver"
        assert op_name == "ResolveMentionEmailThread"
        assert "hashedEmailId" not in query
        assert variables["input"]["filters"]["threadId"]["values"] == ["thread-1"]
        assert variables["input"]["sorting"] == {"field": "messageTimestamp", "order": "asc"}
        return {
            "searchSynclyEmails": {
                "data": [
                    {
                        "emailId": "email-1",
                        "hashedEmailId": "hashed-email-1",
                        "subject": "Discovery follow-up",
                        "direction": "OUTBOUND",
                        "messageTimestamp": "2026-05-01T15:00:00Z",
                        "threadId": "thread-1",
                        "bodyS3Key": "body/key",
                        "preview": "Preview fallback from search result",
                        "from": [{"email": "ae@example.com"}],
                    }
                ],
                "pagination": {"total": 1},
            }
        }

    monkeypatch.setattr(emails, "execute_graphql", fake_execute_graphql)

    result = await emails.resolve_email_entities(
        [{"ref_system": "emails", "ref_type": "email_thread", "ref_id": "thread-1", "label": "Discovery follow-up"}]
    )

    assert len(result) == 1
    assert result[0]["type"] == "email_thread"
    assert "Preview fallback from search result" in result[0]["content"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("ref", "expected_warning"),
    [
        (
            {"ref_system": "emails", "ref_type": "email", "ref_id": "email-1", "label": "Discovery follow-up"},
            "Failed to resolve email mention email-1",
        ),
        (
            {"ref_system": "emails", "ref_type": "email_thread", "ref_id": "thread-1", "label": "Discovery follow-up"},
            "Failed to resolve email thread mention thread-1",
        ),
    ],
)
async def test_email_entity_resolver_logs_tool_errors(monkeypatch, ref, expected_warning):
    async def fake_execute_graphql(*_args, **_kwargs):
        raise ToolError("GraphQL client not available", tool_name="email_entity_resolver")

    warnings: list[str] = []
    monkeypatch.setattr(emails, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(emails.logger, "warning", lambda message: warnings.append(message))

    result = await emails.resolve_email_entities([ref])

    assert result == []
    assert any(expected_warning in warning for warning in warnings)
    assert any("GraphQL client not available" in warning for warning in warnings)


@pytest.mark.asyncio
async def test_meeting_entity_resolver_formats_meeting_context(monkeypatch):
    async def fake_execute_graphql(op_name, _query, variables=None, tool_name=None):
        assert op_name == "ResolveMentionMeeting"
        assert tool_name == "meetings_entity_resolver"
        assert variables == {"uuid": "meeting-1"}
        return {
            "meeting": {
                "uuid": "meeting-1",
                "name": "Discovery Call with Lisa Patel",
                "startDateTime": "2026-05-01T15:00:00+00:00",
                "endDateTime": "2026-05-01T15:30:00+00:00",
                "timezone": "America/New_York",
                "description": "Initial discovery.",
                "hasBotScheduled": True,
                "transcriptActionItems": ["Send pricing", {"text": "Confirm timeline"}],
                "transcriptRisks": [{"description": "Budget unclear"}, "Security review pending"],
                "attendees": [
                    {
                        "name": "Lisa Patel",
                        "email": "lisa@example.com",
                        "isInternal": False,
                        "responseStatus": "accepted",
                    }
                ],
                "note": {"body": "Lisa asked about pricing.", "updatedAt": "2026-05-02T00:00:00Z"},
            }
        }

    monkeypatch.setattr(meetings, "execute_graphql", fake_execute_graphql)

    result = await meetings.resolve_meeting_entities(
        [{"ref_system": "meetings", "ref_type": "meeting", "ref_id": "meeting-1", "label": "Discovery Call"}]
    )

    assert len(result) == 1
    assert result[0]["system"] == "meetings"
    assert result[0]["type"] == "meeting"
    assert result[0]["name"] == "Discovery Call with Lisa Patel"
    assert "<meeting_context" in result[0]["content"]
    assert "Lisa Patel <lisa@example.com>" in result[0]["content"]
    assert "Lisa asked about pricing." in result[0]["content"]
    assert "Transcript action items: Send pricing, Confirm timeline" in result[0]["content"]
    assert "Transcript risks: Budget unclear, Security review pending" in result[0]["content"]
    assert "['Send pricing'" not in result[0]["content"]


@pytest.mark.asyncio
async def test_meeting_entity_resolver_logs_tool_errors(monkeypatch):
    async def fake_execute_graphql(*_args, **_kwargs):
        raise ToolError("GraphQL client not available", tool_name="meetings_entity_resolver")

    warnings: list[str] = []
    monkeypatch.setattr(meetings, "execute_graphql", fake_execute_graphql)
    monkeypatch.setattr(meetings.logger, "warning", lambda message: warnings.append(message))

    result = await meetings.resolve_meeting_entities(
        [{"ref_system": "meetings", "ref_type": "meeting", "ref_id": "meeting-1", "label": "Discovery Call"}]
    )

    assert result == []
    assert any("Failed to resolve meeting mention meeting-1" in warning for warning in warnings)
    assert any("GraphQL client not available" in warning for warning in warnings)
