from __future__ import annotations

from pydantic import ValidationError
import pytest

from app.endpoints import emails
from app.middleware.auth0_middleware import Auth0User

pytestmark = pytest.mark.unit


def _user() -> Auth0User:
    return Auth0User(
        auth0_user_id="auth0|email-user",
        email="user@example.com",
        tenant_name="tenant-a",
    )


def test_send_email_request_rejects_padded_structured_fields() -> None:
    with pytest.raises(ValidationError, match="to cannot include leading or trailing whitespace"):
        emails.SendEmailRequest(to=" user@example.com ", subject="Hi", body="Body")

    with pytest.raises(ValidationError, match="inReplyTo cannot include leading or trailing whitespace"):
        emails.SendEmailRequest(
            to="user@example.com",
            subject="Re: Hi",
            body="Body",
            inReplyTo=" <message-id> ",
            threadId="thread-1",
        )

    with pytest.raises(ValidationError, match="forwardedMessageId cannot include leading or trailing whitespace"):
        emails.SendEmailRequest(
            to="user@example.com",
            subject="",
            body="",
            forwardedMessageId=" message-id ",
        )


def test_email_attachment_ref_rejects_padded_file_id_and_name() -> None:
    with pytest.raises(ValidationError, match=r"attachments\[\]\.file_id cannot include"):
        emails.EmailAttachmentRef(file_id=" file-1 ")

    with pytest.raises(ValidationError, match=r"attachments\[\]\.name cannot include"):
        emails.EmailAttachmentRef(file_id="file-1", name=" report.pdf ")


def test_email_query_request_rejects_padded_or_duplicate_filters() -> None:
    with pytest.raises(ValidationError, match=r"account_ids\[0\] cannot include"):
        emails.EmailQueryRequest(account_ids=[" account-1 "])

    with pytest.raises(ValidationError, match="sender_emails contains duplicate value"):
        emails.EmailQueryRequest(sender_emails=["a@example.com", "a@example.com"])

    with pytest.raises(ValidationError, match="sender_emails contains duplicate value"):
        emails.EmailQueryRequest(sender_emails=["A@example.com", "a@example.com"])

    with pytest.raises(ValidationError):
        emails.EmailQueryRequest(account_ids=["account-1"], direction="inbound")


@pytest.mark.asyncio
async def test_email_mutation_variables_preserve_valid_reply_identifiers(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _resolve_attachments(_attachments, _current_user):
        return []

    monkeypatch.setattr(emails, "_resolve_attachments_for_graphql", _resolve_attachments)

    request = emails.SendEmailRequest(
        to="User@Example.com",
        subject=" Re: Hello ",
        body=" Body ",
        inReplyTo="<message-id>",
        references="<root> <message-id>",
        threadId="thread-1",
    )

    variables = await emails._build_email_mutation_variables(request, _user())

    assert variables["input"]["to"] == "User@Example.com"
    assert variables["input"]["subject"] == " Re: Hello "
    assert variables["input"]["body"] == " Body "
    assert variables["input"]["inReplyTo"] == "<message-id>"
    assert variables["input"]["references"] == "<root> <message-id>"
    assert variables["input"]["threadId"] == "thread-1"
