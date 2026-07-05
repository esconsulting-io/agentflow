from __future__ import annotations

import pytest

from tools.emails import emails_tools

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_send_email_resolves_reply_headers_from_reply_to_email_id(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict = {}

    async def fake_fetch_email_detail(email_id, **kwargs):
        assert email_id == "email-1"
        assert kwargs["tool_name"] == "send_email"
        return {
            "emailId": "email-1",
            "messageId": "provider-message-id",
            "threadId": "thread-1",
            "source": "google",
            "headers": [
                {"name": "Message-ID", "value": "<rfc-message@example.com>"},
                {"name": "References", "value": "<root@example.com>"},
            ],
        }

    async def fake_resolve_file_attachments(file_ids, *, tool_name):
        assert file_ids == []
        assert tool_name == "send_email"
        return []

    async def fake_execute_graphql(operation_name, _query, variables, **_kwargs):
        captured["operation_name"] = operation_name
        captured["variables"] = variables
        return {"sendEmail": {"success": True, "message_id": "sent-message-id"}}

    monkeypatch.setattr(emails_tools, "_fetch_email_detail", fake_fetch_email_detail)
    monkeypatch.setattr(emails_tools, "resolve_file_attachments", fake_resolve_file_attachments)
    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    result = await emails_tools.send_email(
        to="user@example.com",
        subject="Re: Hi",
        body="Body",
        reply_to_email_id="email-1",
    )

    assert result == {
        "success": True,
        "message_id": "sent-message-id",
        "to": "user@example.com",
        "cc": None,
        "bcc": None,
        "subject": "Re: Hi",
        "thread_id": "thread-1",
        "in_reply_to": "<rfc-message@example.com>",
        "is_forward": False,
        "attachment_count": 0,
        "action_handle": {
            "kind": "email_message",
            "origin": "agent",
            "message_id": "sent-message-id",
            "thread_id": "thread-1",
        },
    }
    assert captured["operation_name"] == "SendEmail"
    assert captured["variables"]["input"]["inReplyTo"] == "<rfc-message@example.com>"
    assert captured["variables"]["input"]["references"] == "<root@example.com> <rfc-message@example.com>"
    assert captured["variables"]["input"]["threadId"] == "thread-1"
