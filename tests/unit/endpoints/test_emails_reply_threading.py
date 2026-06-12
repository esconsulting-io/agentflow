from __future__ import annotations

from types import SimpleNamespace

from pydantic import ValidationError
import pytest

from app.endpoints import emails

pytestmark = pytest.mark.unit


def test_email_request_rejects_partial_reply_threading() -> None:
    with pytest.raises(ValidationError, match="Replies require both inReplyTo and threadId"):
        emails.SendEmailRequest(
            to="user@example.com",
            subject="Re: Hi",
            body="Body",
            threadId="thread-1",
        )


@pytest.mark.asyncio
async def test_email_mutation_variables_resolve_reply_to_email_id(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_resolve_attachments(_attachments, _current_user):
        return []

    class FakeClient:
        async def execute(self, operation_name, _query, *, variables, **_kwargs):
            assert operation_name == "SearchReplyEmailMetadata"
            assert variables == {"input": {"filters": {"ids": {"values": ["email-1"]}}, "limit": 1}}
            return {
                "searchSynclyEmails": {
                    "data": [
                        {
                            "emailId": "email-1",
                            "messageId": "provider-message-id",
                            "threadId": "thread-1",
                            "source": "google",
                            "headers": [
                                {"name": "Message-ID", "value": "<rfc-message@example.com>"},
                                {"name": "References", "value": "<root@example.com>"},
                            ],
                        }
                    ]
                }
            }

    async def fake_get_graphql_client():
        return FakeClient()

    monkeypatch.setattr(emails, "_resolve_attachments_for_graphql", fake_resolve_attachments)
    monkeypatch.setattr(emails, "get_graphql_client", fake_get_graphql_client)

    request = emails.SendEmailRequest(
        to="user@example.com",
        subject="Re: Hi",
        body="Body",
        replyToEmailId="email-1",
    )

    variables = await emails._build_email_mutation_variables(request, SimpleNamespace(tenant_name="tenant"))

    assert variables["input"]["inReplyTo"] == "<rfc-message@example.com>"
    assert variables["input"]["references"] == "<root@example.com> <rfc-message@example.com>"
    assert variables["input"]["threadId"] == "thread-1"
