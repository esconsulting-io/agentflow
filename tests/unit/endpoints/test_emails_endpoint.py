from __future__ import annotations

from fastapi import HTTPException
from fastapi.security import HTTPAuthorizationCredentials
from pydantic import ValidationError
import pytest

from app.endpoints import emails
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.exceptions import ToolError
from framework.services.graphql_client import GraphQLClientError
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = pytest.mark.unit


def _user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|email-user"),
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

    with pytest.raises(ValidationError, match="replyToEmailId cannot include leading or trailing whitespace"):
        emails.SendEmailRequest(
            to="user@example.com",
            subject="Re: Hi",
            body="Body",
            replyToEmailId=" email-1 ",
        )

    with pytest.raises(ValidationError, match="Replies require both inReplyTo and threadId"):
        emails.SendEmailRequest(
            to="user@example.com",
            subject="Re: Hi",
            body="Body",
            threadId="thread-1",
        )

    with pytest.raises(ValidationError, match="Replies require both inReplyTo and threadId"):
        emails.SendEmailRequest(
            to="user@example.com",
            subject="Re: Hi",
            body="Body",
            inReplyTo="<message-id>",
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


@pytest.mark.asyncio
async def test_email_mutation_variables_resolve_reply_to_email_id(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _resolve_attachments(_attachments, _current_user):
        return []

    class FakeClient:
        async def execute(self, operation_name, _query, *, variables, **kwargs):
            assert operation_name == "SearchReplyEmailMetadata"
            assert variables == {"input": {"filters": {"ids": {"values": ["email-1"]}}, "limit": 1}}
            assert kwargs["bearer_token_override"] is None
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

    async def _get_graphql_client():
        return FakeClient()

    monkeypatch.setattr(emails, "_resolve_attachments_for_graphql", _resolve_attachments)
    monkeypatch.setattr(emails, "get_graphql_client", _get_graphql_client)

    request = emails.SendEmailRequest(
        to="user@example.com",
        subject="Re: Hi",
        body="Body",
        replyToEmailId="email-1",
        threadId="thread-1",
    )

    variables = await emails._build_email_mutation_variables(request, _user())

    assert variables["input"]["inReplyTo"] == "<rfc-message@example.com>"
    assert variables["input"]["references"] == "<root@example.com> <rfc-message@example.com>"
    assert variables["input"]["threadId"] == "thread-1"


@pytest.mark.asyncio
async def test_email_mutation_variables_reject_mismatched_reply_thread(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _resolve_attachments(_attachments, _current_user):
        return []

    class FakeClient:
        async def execute(self, *_args, **_kwargs):
            return {
                "searchSynclyEmails": {
                    "data": [
                        {
                            "emailId": "email-1",
                            "messageId": "provider-message-id",
                            "threadId": "actual-thread",
                            "source": "microsoft",
                            "headers": [],
                        }
                    ]
                }
            }

    async def _get_graphql_client():
        return FakeClient()

    monkeypatch.setattr(emails, "_resolve_attachments_for_graphql", _resolve_attachments)
    monkeypatch.setattr(emails, "get_graphql_client", _get_graphql_client)

    request = emails.SendEmailRequest(
        to="user@example.com",
        subject="Re: Hi",
        body="Body",
        replyToEmailId="email-1",
        threadId="wrong-thread",
    )

    with pytest.raises(HTTPException) as exc_info:
        await emails._build_email_mutation_variables(request, _user())

    assert exc_info.value.status_code == 400


@pytest.mark.asyncio
async def test_email_mutation_variables_use_microsoft_provider_id_before_rfc_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _resolve_attachments(_attachments, _current_user):
        return []

    class FakeClient:
        async def execute(self, *_args, **_kwargs):
            return {
                "searchSynclyEmails": {
                    "data": [
                        {
                            "emailId": "email-1",
                            "messageId": "provider-message-id",
                            "threadId": "thread-1",
                            "source": "microsoft",
                            "headers": [{"name": "Message-ID", "value": "<rfc-message@example.com>"}],
                        }
                    ]
                }
            }

    async def _get_graphql_client():
        return FakeClient()

    monkeypatch.setattr(emails, "_resolve_attachments_for_graphql", _resolve_attachments)
    monkeypatch.setattr(emails, "get_graphql_client", _get_graphql_client)

    request = emails.SendEmailRequest(
        to="user@example.com",
        subject="Re: Hi",
        body="Body",
        replyToEmailId="email-1",
    )

    variables = await emails._build_email_mutation_variables(request, _user())

    assert variables["input"]["inReplyTo"] == "provider-message-id"
    assert "references" not in variables["input"]
    assert variables["input"]["threadId"] == "thread-1"


@pytest.mark.asyncio
async def test_query_emails_uses_idempotent_retry_profile_for_search(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    class FakeGraphQLClient:
        async def execute(self, operation_name: str, _query: str, **kwargs):
            calls.append({"operation_name": operation_name, "kwargs": kwargs})
            return {"searchSynclyEmails": {"data": []}}

    async def _fake_get_graphql_client():
        return FakeGraphQLClient()

    monkeypatch.setattr(emails, "get_graphql_client", _fake_get_graphql_client)

    result = await emails.query_emails(
        emails.EmailQueryRequest(account_ids=["account-1"]),
        _current_user=_user(),
        credentials=HTTPAuthorizationCredentials(scheme="Bearer", credentials="user-token"),
    )

    assert result == []
    assert calls == [
        {
            "operation_name": "SearchSynclyEmails",
            "kwargs": {
                "variables": {
                    "input": {
                        "days": 60,
                        "limit": 20,
                        "offset": 0,
                        "accountIds": ["account-1"],
                    }
                },
                "profile": "default",
                "bearer_token_override": "user-token",
                "idempotent": True,
            },
        }
    ]


@pytest.mark.asyncio
async def test_query_emails_reports_graphql_dependency_unavailable_without_internal_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    log_calls: list[tuple[str, dict[str, object]]] = []

    def _capture_warning(message: str, **kwargs: object) -> None:
        log_calls.append((message, kwargs))

    class UnavailableGraphQLClient:
        async def execute(self, *_args, **_kwargs):
            raise GraphQLClientError(
                "All connection attempts failed; authorization: Bearer secret-token-value",
                attempts=3,
            )

    async def _fake_get_graphql_client():
        return UnavailableGraphQLClient()

    monkeypatch.setattr(emails, "get_graphql_client", _fake_get_graphql_client)
    monkeypatch.setattr(emails.logger, "warning", _capture_warning)

    with pytest.raises(HTTPException) as exc_info:
        await emails.query_emails(
            emails.EmailQueryRequest(sender_emails=["sender@example.com"]),
            _current_user=_user(),
            credentials=None,
        )

    assert exc_info.value.status_code == 503
    assert exc_info.value.detail == "Syncly email query integration is unavailable."
    assert "graphql_client" not in exc_info.value.detail
    assert "secret-token-value" not in exc_info.value.detail
    assert "secret-token-value" not in str(log_calls)
    assert "authorization: [REDACTED]" in log_calls[0][0]


@pytest.mark.asyncio
async def test_query_emails_reports_graphql_contract_failure_as_redacted_bad_gateway(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class BrokenGraphQLClient:
        async def execute(self, *_args, **_kwargs):
            raise ToolError(
                "Cannot query field searchSynclyEmails; api_key=secret-key",
                tool_name="graphql_client",
                error_type="GRAPHQL_ERRORS",
            )

    async def _fake_get_graphql_client():
        return BrokenGraphQLClient()

    monkeypatch.setattr(emails, "get_graphql_client", _fake_get_graphql_client)

    with pytest.raises(HTTPException) as exc_info:
        await emails.query_emails(
            emails.EmailQueryRequest(sender_emails=["sender@example.com"]),
            _current_user=_user(),
            credentials=None,
        )

    assert exc_info.value.status_code == 502
    assert exc_info.value.detail == "Syncly email query integration returned an invalid response."
    assert "graphql_client" not in exc_info.value.detail
    assert "secret-key" not in exc_info.value.detail


@pytest.mark.asyncio
async def test_query_emails_applies_offset_after_merging_or_filter_groups(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    def _row(message_id: str, timestamp: str) -> dict[str, object]:
        return {
            "emailId": f"email-{message_id}",
            "messageId": message_id,
            "subject": message_id,
            "messageTimestamp": timestamp,
            "from": [{"email": "sender@example.com"}],
            "to": [{"email": "recipient@example.com"}],
        }

    class FakeGraphQLClient:
        async def execute(self, operation_name: str, _query: str, **kwargs):
            query_input = kwargs["variables"]["input"]
            calls.append({"operation_name": operation_name, "input": dict(query_input)})
            if "senderEmails" in query_input:
                data = [_row("m4", "2026-06-11T04:00:00Z"), _row("m3", "2026-06-11T03:00:00Z")]
            elif "recipientEmails" in query_input:
                data = [_row("m3", "2026-06-11T03:00:00Z"), _row("m2", "2026-06-11T02:00:00Z")]
            else:
                data = [_row("m1", "2026-06-11T01:00:00Z")]
            return {"searchSynclyEmails": {"data": data}}

    async def _fake_get_graphql_client():
        return FakeGraphQLClient()

    monkeypatch.setattr(emails, "get_graphql_client", _fake_get_graphql_client)

    result = await emails.query_emails(
        emails.EmailQueryRequest(
            account_ids=["account-1"],
            sender_emails=["sender@example.com"],
            recipient_emails=["recipient@example.com"],
            limit=2,
            offset=1,
        ),
        _current_user=_user(),
        credentials=None,
    )

    assert [email.message_id for email in result] == ["m3", "m2"]
    assert len(calls) == 3
    assert all(call["input"]["limit"] == 3 for call in calls)
    assert all(call["input"]["offset"] == 0 for call in calls)


@pytest.mark.asyncio
async def test_query_emails_pages_merged_filter_groups_without_oversized_backend_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[dict[str, object]] = []

    def _row(message_id: str) -> dict[str, object]:
        return {
            "emailId": f"email-{message_id}",
            "messageId": message_id,
            "subject": message_id,
            "messageTimestamp": "2026-06-11T00:00:00Z",
            "from": [{"email": "sender@example.com"}],
            "to": [{"email": "recipient@example.com"}],
        }

    class FakeGraphQLClient:
        async def execute(self, operation_name: str, _query: str, **kwargs):
            query_input = kwargs["variables"]["input"]
            calls.append({"operation_name": operation_name, "input": dict(query_input)})
            group = "sender" if "senderEmails" in query_input else "recipient"
            offset = query_input["offset"]
            limit = query_input["limit"]
            return {"searchSynclyEmails": {"data": [_row(f"{group}-{offset + index:03d}") for index in range(limit)]}}

    async def _fake_get_graphql_client():
        return FakeGraphQLClient()

    monkeypatch.setattr(emails, "get_graphql_client", _fake_get_graphql_client)

    result = await emails.query_emails(
        emails.EmailQueryRequest(
            sender_emails=["sender@example.com"],
            recipient_emails=["recipient@example.com"],
            limit=1,
            offset=100,
        ),
        _current_user=_user(),
        credentials=None,
    )

    assert len(result) == 1
    assert [call["input"]["limit"] for call in calls] == [100, 1, 100, 1]
    assert [call["input"]["offset"] for call in calls] == [0, 100, 0, 100]


@pytest.mark.asyncio
async def test_query_emails_rejects_unbounded_merged_filter_window(monkeypatch: pytest.MonkeyPatch) -> None:
    class FakeGraphQLClient:
        async def execute(self, *_args, **_kwargs):
            raise AssertionError("query should be rejected before backend execution")

    async def _fake_get_graphql_client():
        return FakeGraphQLClient()

    monkeypatch.setattr(emails, "get_graphql_client", _fake_get_graphql_client)

    with pytest.raises(emails.HTTPException) as exc_info:
        await emails.query_emails(
            emails.EmailQueryRequest(
                sender_emails=["sender@example.com"],
                recipient_emails=["recipient@example.com"],
                limit=1,
                offset=emails._MAX_MERGED_EMAIL_QUERY_WINDOW,
            ),
            _current_user=_user(),
            credentials=None,
        )

    assert exc_info.value.status_code == 400
    assert "offset + limit" in exc_info.value.detail
