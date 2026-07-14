import base64

from graphql import parse
from graphql.language import FieldNode, OperationDefinitionNode
import pytest

from config.settings import MAIN_AGENT_NAME
from framework.exceptions import ToolError
from tools.emails import emails_tools
from tools.emails.emails_tools import EMAILS_AGENT_NAME

pytestmark = [pytest.mark.unit]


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


def _selection_fields(query: str, field_name: str) -> tuple[str, ...]:
    document = parse(query)
    for definition in document.definitions:
        if not isinstance(definition, OperationDefinitionNode):
            continue
        for selection in definition.selection_set.selections:
            if isinstance(selection, FieldNode) and selection.name.value == field_name:
                if selection.selection_set is None:
                    raise AssertionError(f"{field_name} has no selection set")
                return tuple(
                    nested.name.value for nested in selection.selection_set.selections if isinstance(nested, FieldNode)
                )
    raise AssertionError(f"{field_name} not found in GraphQL document")


def _reply_wait(thread_id: str) -> dict:
    event_filter = {
        "filters": [
            {"field": "direction", "operator": "eq", "value": "INBOUND"},
            {"field": "threadId", "operator": "eq", "value": thread_id},
        ]
    }
    return {
        "kind": "same_thread_email_reply",
        "event_id": "mail.email_received",
        "event_filter": event_filter,
        "catalog_lookup": {
            "tool": "list_goal_wait_events",
            "event_id": "mail.email_received",
        },
        "wait_for_any_branch": {
            "id": "reply_received",
            "label": "Inbound reply on this email thread",
            "wait_type": "event",
            "event_id": "mail.email_received",
            "event_filter": event_filter,
        },
        "contract": (
            "Use this branch for same-thread reply waits. Keep direction=INBOUND exactly. Do not add sender, body, "
            "token, or subject filters unless list_goal_wait_events exposes those exact wait_filter_fields for "
            "mail.email_received."
        ),
    }


def test_email_tool_schemas_advertise_bounds_and_patterns():
    search_tool = emails_tools.emails.get()
    search_schema = _schema_for(emails_tools.emails)
    assert "rep_ids=['self']" in search_tool.description
    assert 'rep_ids=["self"]' in search_schema["properties"]["rep_ids"]["description"]
    assert search_schema["properties"]["limit"]["minimum"] == 1
    assert search_schema["properties"]["limit"]["maximum"] == emails_tools.MAX_EMAIL_SEARCH_LIMIT
    assert search_schema["properties"]["offset"]["minimum"] == 0
    assert search_schema["properties"]["offset"]["maximum"] == emails_tools.MAX_EMAIL_OFFSET
    assert _schema_branch(search_schema, "sender_email", "string")["pattern"] == emails_tools.EMAIL_PATTERN
    account_ids_schema = _schema_branch(search_schema, "account_ids", "array")
    assert account_ids_schema["minItems"] == 1
    assert account_ids_schema["maxItems"] == emails_tools.MAX_EMAIL_FILTER_IDS

    get_email_schema = _schema_for(emails_tools.get_email)
    assert get_email_schema["properties"]["max_chars"]["minimum"] == 1
    assert get_email_schema["properties"]["max_chars"]["maximum"] == emails_tools.MAX_EMAIL_BODY_CHARS
    assert "Body defaults to 50,000 chars" in emails_tools.get_email.get().description

    threads_schema = _schema_for(emails_tools.email_threads)
    assert threads_schema["properties"]["offset"]["maximum"] == emails_tools.MAX_EMAIL_THREAD_OFFSET
    assert threads_schema["properties"]["limit"]["maximum"] == emails_tools.MAX_EMAIL_THREAD_LIMIT

    send_schema = _schema_for(emails_tools.send_email)
    assert set(send_schema["required"]) == {"to"}
    assert "requires user approval" in emails_tools.send_email.get().description
    assert "comma" in send_schema["properties"]["to"]["description"]
    assert send_schema["properties"]["to"]["maxLength"] == emails_tools.MAX_EMAIL_RECIPIENTS_CHARS
    assert "comma" in _schema_branch(send_schema, "cc", "string")["description"]
    assert _schema_branch(send_schema, "cc", "string")["maxLength"] == emails_tools.MAX_EMAIL_RECIPIENTS_CHARS
    assert "comma" in _schema_branch(send_schema, "bcc", "string")["description"]
    assert _schema_branch(send_schema, "bcc", "string")["maxLength"] == emails_tools.MAX_EMAIL_RECIPIENTS_CHARS
    attachments_schema = _schema_branch(send_schema, "attachments", "array")
    assert attachments_schema["minItems"] == 1
    assert attachments_schema["maxItems"] == emails_tools.MAX_EMAIL_ATTACHMENTS
    attachment_schema = _schema_for(emails_tools.get_email_attachment)
    assert attachment_schema["properties"]["max_chars"]["minimum"] == 1
    assert attachment_schema["properties"]["max_chars"]["maximum"] == emails_tools.MAX_EMAIL_ATTACHMENT_TEXT_CHARS
    manage_email_tool = emails_tools.manage_email.get()
    assert "Trash/restore additionally require record_id" in manage_email_tool.description
    assert "allow_db_only_when_not_found" not in _schema_for(emails_tools.manage_email)["properties"]


def test_send_email_is_available_to_main_and_emails_agents():
    from agents.tool_defaults import SYSTEM_AGENT_TOOL_DEFAULTS

    consumers = {agent_name for agent_name, tools in SYSTEM_AGENT_TOOL_DEFAULTS.items() if "send_email" in tools}
    assert consumers == {
        MAIN_AGENT_NAME,
        EMAILS_AGENT_NAME,
    }
    assert emails_tools.send_email.get().requires_approval() is True


def test_send_email_mutation_matches_api_response_contract():
    assert _selection_fields(emails_tools.SEND_EMAIL_MUTATION, "sendEmail") == (
        "success",
        "message_id",
        "thread_id",
        "message",
    )


def test_email_results_use_email_id_as_the_single_email_identifier():
    assert "emailId" in emails_tools.FETCH_EMAILS_QUERY
    assert "emailId" in emails_tools.FETCH_THREAD_EMAILS_QUERY
    assert "body @include" in emails_tools.SEARCH_EMAIL_BY_ID_QUERY
    assert "getEmailBody" not in emails_tools.SEARCH_EMAIL_BY_ID_QUERY
    assert "hashedEmailId" not in emails_tools.FETCH_EMAILS_QUERY
    assert "hashedEmailId" not in emails_tools.FETCH_THREAD_EMAILS_QUERY

    compact = emails_tools._compact_email(
        {
            "emailId": "email-1",
            "hashedEmailId": "hashed-1",
            "messageId": "message-1",
            "threadId": "thread-1",
        }
    )
    assert compact["email_id"] == "email-1"


@pytest.mark.asyncio
async def test_emails_defaults_unscoped_search_to_current_user_scope(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["operation_name"] = operation_name
        captured["variables"] = variables
        captured["kwargs"] = kwargs
        return {"searchSynclyEmails": {"data": [], "pagination": {"total": 0, "offset": 0, "limit": 25}}}

    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    result = await emails_tools.emails(sender_email="External@Example.com")

    assert result["count"] == 0
    assert result["total"] == 0
    assert result["scope"] == "self"
    assert result["scope_filters"] == {}
    assert result["pagination"] == {"offset": 0, "limit": 25, "has_more": False}
    assert captured["operation_name"] == "SearchSynclyEmails"
    assert captured["kwargs"]["tool_name"] == "emails"
    assert captured["variables"]["input"]["senderEmails"] == ["External@Example.com"]
    assert captured["variables"]["input"]["repIds"] == ["self"]


@pytest.mark.asyncio
async def test_emails_reports_explicit_current_user_rep_filter(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return {"searchSynclyEmails": {"data": [], "pagination": {"total": 0}}}

    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    result = await emails_tools.emails(rep_ids=["self"])

    assert captured["variables"]["input"]["repIds"] == ["self"]
    assert result["scope"] == "self"
    assert result["scope_filters"] == {"rep_ids": ["self"]}


@pytest.mark.asyncio
async def test_emails_account_scope_does_not_add_current_user_rep_filter(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return {"searchSynclyEmails": {"data": [], "pagination": {"total": 0}}}

    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    result = await emails_tools.emails(account_id="account-1")

    assert captured["variables"]["input"]["accountId"] == "account-1"
    assert "repIds" not in captured["variables"]["input"]
    assert result["scope"] == "filtered"
    assert result["scope_filters"] == {"account_id": "account-1"}


@pytest.mark.asyncio
async def test_emails_rejects_malformed_filters_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for invalid filters")

    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="sender_email is required"):
        await emails_tools.emails(sender_email="")

    with pytest.raises(ToolError, match="surrounding whitespace"):
        await emails_tools.emails(sender_email=" external@example.com ")

    with pytest.raises(ToolError, match="account_ids cannot be empty"):
        await emails_tools.emails(account_ids=[])

    with pytest.raises(ToolError, match="surrounding whitespace"):
        await emails_tools.emails(account_ids=[" account-1 "])

    with pytest.raises(ToolError, match="surrounding whitespace"):
        await emails_tools.emails(account_id=" account-1 ")

    with pytest.raises(ToolError, match="not both"):
        await emails_tools.emails(account_id="a1", account_ids=["a2"])

    with pytest.raises(ToolError, match="Use either days"):
        await emails_tools.emails(days=30, start_date_time="2026-05-01T00:00:00Z")

    with pytest.raises(ToolError, match="end_date_time must be after"):
        await emails_tools.emails(
            start_date_time="2026-05-02T00:00:00Z",
            end_date_time="2026-05-01T00:00:00Z",
        )

    with pytest.raises(ToolError, match="must include a timezone"):
        await emails_tools.emails(start_date_time="2026-05-01T00:00:00")


@pytest.mark.asyncio
async def test_get_email_returns_attachment_metadata_and_full_default_body(monkeypatch):
    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        assert "getEmailBody" not in query
        if operation_name == "SearchEmailById":
            assert variables["includeBody"] is True
            return {
                "searchSynclyEmails": {
                    "data": [
                        {
                            "emailId": "email-1",
                            "messageId": "msg-1",
                            "threadId": "thread-1",
                            "subject": "Attachment",
                            "from": [{"email": "alex@example.com"}],
                            "to": [{"email": "sam@example.com"}],
                            "headers": [{"name": "List-Unsubscribe", "value": "<mailto:unsubscribe@example.com>"}],
                            "bodyS3Key": "body/key",
                            "body": "<p>" + ("x" * (emails_tools._MAX_BODY_CHARS + 10)) + "</p>",
                            "attachments": [
                                {
                                    "id": "att-1",
                                    "providerAttachmentId": "provider-att-1",
                                    "fileName": "Plan.pdf",
                                    "contentType": "application/pdf",
                                    "sizeBytes": 123,
                                    "isInline": False,
                                    "contentId": "cid-1",
                                }
                            ],
                        }
                    ]
                }
            }
        raise AssertionError(f"Unexpected GraphQL operation: {operation_name}")

    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    result = await emails_tools.get_email("email-1")

    email = result["email"]
    assert email["attachments"] == [
        {
            "attachment_id": "att-1",
            "provider_attachment_id": "provider-att-1",
            "name": "Plan.pdf",
            "content_type": "application/pdf",
            "size_bytes": 123,
            "is_inline": False,
            "content_id": "cid-1",
        }
    ]
    assert email["headers"] == [{"name": "List-Unsubscribe", "value": "<mailto:unsubscribe@example.com>"}]
    assert len(email["body"]) == emails_tools._MAX_BODY_CHARS + 10
    assert email["body_truncated"] is False
    assert email["body_char_limit"] == emails_tools.MAX_EMAIL_BODY_CHARS


@pytest.mark.asyncio
async def test_get_email_respects_larger_body_cap(monkeypatch):
    long_body = "x" * 20_000

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        assert operation_name == "SearchEmailById"
        return {
            "searchSynclyEmails": {
                "data": [
                    {
                        "emailId": "email-1",
                        "messageId": "msg-1",
                        "threadId": "thread-1",
                        "subject": "Long contract",
                        "from": [{"email": "alex@example.com"}],
                        "to": [{"email": "sam@example.com"}],
                        "body": f"<p>{long_body}</p>",
                    }
                ]
            }
        }

    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    result = await emails_tools.get_email("email-1", max_chars=20_000)

    email = result["email"]
    assert email["body"] == long_body
    assert email["body_truncated"] is False
    assert email["body_char_limit"] == 20_000


@pytest.mark.asyncio
async def test_get_email_attachment_returns_bounded_text_preview(monkeypatch):
    text = "Attachment body " + ("x" * 20)
    encoded = base64.b64encode(text.encode()).decode()

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        assert operation_name == "OpenEmailAttachment"
        assert variables == {"attachmentId": "att-1"}
        assert kwargs["tool_name"] == "get_email_attachment"
        return {
            "openEmailAttachment": {
                "url": f"data:text/plain;base64,{encoded}",
                "cached": True,
                "expiresAt": None,
            }
        }

    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    result = await emails_tools.get_email_attachment("att-1", filename="notes.txt", max_chars=18)

    assert result["attachment"] == {
        "attachment_id": "att-1",
        "filename": "notes.txt",
        "content_type": "text/plain",
        "byte_count": len(text.encode()),
        "cached": True,
        "text_available": True,
        "text_truncated": True,
        "text_char_limit": 18,
        "summary": "Text file with 3 words",
        "text": "Attachment body xx...",
    }


@pytest.mark.asyncio
async def test_get_email_attachment_rejects_invalid_contract(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not run for invalid attachment ids")

    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="attachment_id cannot contain surrounding whitespace"):
        await emails_tools.get_email_attachment(" att-1 ")


@pytest.mark.asyncio
async def test_email_threads_reports_bounded_pagination(monkeypatch):
    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        assert operation_name == "SearchSynclyEmails"
        assert variables["input"]["limit"] == 5
        return {
            "searchSynclyEmails": {
                "data": [
                    {
                        "threadId": "thread-1",
                        "messageId": "message-1",
                        "subject": "Older",
                        "messageTimestamp": "2026-05-01T00:00:00Z",
                    },
                    {
                        "threadId": "thread-2",
                        "messageId": "message-2",
                        "subject": "Newer",
                        "messageTimestamp": "2026-05-02T00:00:00Z",
                    },
                ]
            }
        }

    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    result = await emails_tools.email_threads(account_id="account-1", limit=1)

    assert result["count"] == 2
    assert result["pagination"] == {"total": 2, "offset": 0, "limit": 1, "has_more": True}
    assert [thread["thread_id"] for thread in result["threads"]] == ["thread-2"]


def test_email_threads_schema_advertises_account_only_contract():
    threads_schema = _schema_for(emails_tools.email_threads)
    properties = threads_schema["properties"]

    # account_id is the sole required input; the removed dual-shape fields must not be advertised.
    assert "account_id" in properties
    assert threads_schema.get("required") == ["account_id"]
    assert "record_id" not in properties
    assert "days" not in properties


@pytest.mark.asyncio
async def test_email_threads_rejects_missing_or_blank_account_id_before_graphql(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for invalid account_id")

    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="account_id is required"):
        await emails_tools.email_threads(account_id="")

    with pytest.raises(ToolError, match="surrounding whitespace"):
        await emails_tools.email_threads(account_id=" account-1 ")


@pytest.mark.asyncio
async def test_email_threads_sends_account_only_graphql_variables(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["operation_name"] = operation_name
        captured["variables"] = variables
        captured["kwargs"] = kwargs
        return {"searchSynclyEmails": {"data": []}}

    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    await emails_tools.email_threads(account_id="account-1", offset=2, limit=4)

    assert captured["operation_name"] == "SearchSynclyEmails"
    assert captured["kwargs"]["tool_name"] == "email_threads"
    # (offset + limit) * 5 = 30, well under the MAX_EMAIL_THREAD_SCAN cap.
    assert captured["variables"] == {"input": {"limit": 30, "accountId": "account-1"}}


@pytest.mark.asyncio
async def test_email_threads_caps_scan_limit_at_max(monkeypatch):
    captured: dict = {}

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["variables"] = variables
        return {"searchSynclyEmails": {"data": []}}

    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    # (offset + limit) * 5 = (100 + 50) * 5 = 750, must clamp to MAX_EMAIL_THREAD_SCAN.
    await emails_tools.email_threads(
        account_id="account-1",
        offset=emails_tools.MAX_EMAIL_THREAD_OFFSET,
        limit=emails_tools.MAX_EMAIL_THREAD_LIMIT,
    )

    assert captured["variables"]["input"]["limit"] == emails_tools.MAX_EMAIL_THREAD_SCAN


@pytest.mark.asyncio
async def test_send_email_validates_recipients_and_attachment_ids(monkeypatch):
    captured: dict = {}

    async def fake_resolve_file_attachments(file_ids, *, tool_name):
        captured["file_ids"] = file_ids
        captured["attachment_tool_name"] = tool_name
        return []

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["operation_name"] = operation_name
        captured["variables"] = variables
        captured["kwargs"] = kwargs
        return {"sendEmail": {"success": True, "message_id": "msg-1", "thread_id": "thread-1"}}

    monkeypatch.setattr(emails_tools, "resolve_file_attachments", fake_resolve_file_attachments)
    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    result = await emails_tools.send_email(
        to="USER@Example.com, second@example.com, third@example.com",
        subject=" Hi ",
        body=" Body ",
        cc="A@Example.com, team@example.com",
        bcc="audit@example.com, legal@example.com",
        attachments=["file-1"],
    )

    assert result == {
        "success": True,
        "message_id": "msg-1",
        "thread_id": "thread-1",
        "available_goal_waits": [_reply_wait("thread-1")],
        "action_handle": {
            "kind": "email_message",
            "origin": "agent",
            "message_id": "msg-1",
            "thread_id": "thread-1",
        },
    }
    assert "provider_message_id" not in result
    assert "provider" not in result["action_handle"]
    assert captured["file_ids"] == ["file-1"]
    assert captured["attachment_tool_name"] == "send_email"
    assert captured["operation_name"] == "SendEmail"
    assert captured["kwargs"]["tool_name"] == "send_email"
    assert captured["variables"]["input"]["to"] == "USER@Example.com, second@example.com, third@example.com"
    assert captured["variables"]["input"]["subject"] == " Hi "
    assert captured["variables"]["input"]["body"] == " Body "
    assert captured["variables"]["input"]["cc"] == "A@Example.com, team@example.com"
    assert captured["variables"]["input"]["bcc"] == "audit@example.com, legal@example.com"


@pytest.mark.asyncio
async def test_send_email_does_not_guess_thread_id_when_api_omits_it(monkeypatch):
    async def fake_resolve_file_attachments(file_ids, *, tool_name):
        assert file_ids == []
        assert tool_name == "send_email"
        return []

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        assert operation_name == "SendEmail"
        assert variables["input"]["threadId"] == "thread-input"
        return {"sendEmail": {"success": True, "message_id": "msg-1"}}

    monkeypatch.setattr(emails_tools, "resolve_file_attachments", fake_resolve_file_attachments)
    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    result = await emails_tools.send_email(
        to="user@example.com",
        subject="Re: Hi",
        body="Body",
        in_reply_to="provider-message-id",
        thread_id="thread-input",
    )

    assert result == {
        "success": True,
        "message_id": "msg-1",
        "action_handle": {
            "kind": "email_message",
            "origin": "agent",
            "message_id": "msg-1",
        },
    }


@pytest.mark.asyncio
async def test_send_email_resolves_reply_headers_from_reply_to_email_id(monkeypatch):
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

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["operation_name"] = operation_name
        captured["variables"] = variables
        return {"sendEmail": {"success": True, "message_id": "sent-message-id", "thread_id": "thread-1"}}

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
        "thread_id": "thread-1",
        "available_goal_waits": [_reply_wait("thread-1")],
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


@pytest.mark.asyncio
async def test_send_email_resolves_microsoft_reply_to_email_id_with_provider_id(monkeypatch):
    captured: dict = {}

    async def fake_fetch_email_detail(email_id, **kwargs):
        assert email_id == "email-1"
        assert kwargs["tool_name"] == "send_email"
        return {
            "emailId": "email-1",
            "messageId": "provider-message-id",
            "threadId": "thread-1",
            "source": "microsoft",
            "headers": [{"name": "Message-ID", "value": "<rfc-message@example.com>"}],
        }

    async def fake_resolve_file_attachments(file_ids, *, tool_name):
        assert file_ids == []
        assert tool_name == "send_email"
        return []

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["operation_name"] = operation_name
        captured["variables"] = variables
        return {"sendEmail": {"success": True, "message_id": "sent-message-id", "thread_id": "thread-1"}}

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
        "thread_id": "thread-1",
        "available_goal_waits": [_reply_wait("thread-1")],
        "action_handle": {
            "kind": "email_message",
            "origin": "agent",
            "message_id": "sent-message-id",
            "thread_id": "thread-1",
        },
    }
    assert captured["operation_name"] == "SendEmail"
    assert captured["variables"]["input"]["inReplyTo"] == "provider-message-id"
    assert "references" not in captured["variables"]["input"]
    assert captured["variables"]["input"]["threadId"] == "thread-1"


@pytest.mark.asyncio
async def test_send_email_rejects_reply_to_email_without_rfc_message_id(monkeypatch):
    async def fake_fetch_email_detail(email_id, **kwargs):
        return {
            "emailId": email_id,
            "messageId": "provider-message-id",
            "threadId": "thread-1",
            "source": "google",
            "headers": [],
        }

    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL send should not run when reply headers are missing")

    monkeypatch.setattr(emails_tools, "_fetch_email_detail", fake_fetch_email_detail)
    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="missing an RFC Message-ID header"):
        await emails_tools.send_email(
            to="user@example.com",
            subject="Re: Hi",
            body="Body",
            reply_to_email_id="email-1",
        )


@pytest.mark.asyncio
async def test_send_email_rejects_success_without_message_id(monkeypatch):
    async def fake_resolve_file_attachments(file_ids, *, tool_name):
        assert file_ids == []
        assert tool_name == "send_email"
        return []

    async def fake_execute_graphql(*args, **kwargs):
        return {"sendEmail": {"success": True, "message_id": None}}

    monkeypatch.setattr(emails_tools, "resolve_file_attachments", fake_resolve_file_attachments)
    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="did not return a valid message_id"):
        await emails_tools.send_email(to="user@example.com", subject="Hi", body="Body")


@pytest.mark.asyncio
async def test_send_email_rejects_invalid_recipients_and_attachment_count(monkeypatch):
    async def fake_resolve_file_attachments(*args, **kwargs):
        raise AssertionError("Attachment resolution should not run for invalid inputs")

    monkeypatch.setattr(emails_tools, "resolve_file_attachments", fake_resolve_file_attachments)

    with pytest.raises(ToolError, match="to\\[\\] contains an invalid email address"):
        await emails_tools.send_email(to="not-an-email", subject="Hi", body="Body")

    with pytest.raises(ToolError, match="to contains duplicate email address"):
        await emails_tools.send_email(
            to="A@Example.com, a@example.com",
            subject="Hi",
            body="Body",
        )

    with pytest.raises(ToolError, match="cc\\[\\] contains an invalid email address"):
        await emails_tools.send_email(to="user@example.com", subject="Hi", body="Body", cc="not-an-email")

    with pytest.raises(ToolError, match="cc contains duplicate email address"):
        await emails_tools.send_email(
            to="user@example.com",
            subject="Hi",
            body="Body",
            cc="A@Example.com, a@example.com",
        )

    with pytest.raises(ToolError, match="attachments contains duplicate file ID"):
        await emails_tools.send_email(
            to="user@example.com",
            subject="Hi",
            body="Body",
            attachments=["file-1", "file-1"],
        )

    with pytest.raises(ToolError, match="surrounding whitespace"):
        await emails_tools.send_email(
            to="user@example.com",
            subject="Hi",
            body="Body",
            attachments=[" file-1 "],
        )

    with pytest.raises(ToolError, match="attachments cannot include more"):
        await emails_tools.send_email(
            to="user@example.com",
            subject="Hi",
            body="Body",
            attachments=[f"file-{index}" for index in range(emails_tools.MAX_EMAIL_ATTACHMENTS + 1)],
        )

    with pytest.raises(ToolError, match="Replies require both in_reply_to and thread_id"):
        await emails_tools.send_email(
            to="user@example.com",
            subject="Re: Hi",
            body="Body",
            in_reply_to="<msg-1@example.com>",
        )

    with pytest.raises(ToolError, match="references cannot contain surrounding whitespace"):
        await emails_tools.send_email(
            to="user@example.com",
            subject="Re: Hi",
            body="Body",
            in_reply_to="<msg-1@example.com>",
            references=" <msg-1@example.com> ",
            thread_id="thread-1",
        )

    with pytest.raises(ToolError, match="surrounding whitespace"):
        await emails_tools.send_email(
            to="user@example.com",
            subject="Re: Hi",
            body="Body",
            in_reply_to=" <msg-1@example.com> ",
            thread_id="thread-1",
        )

    with pytest.raises(ToolError, match="forwarded_message_id cannot be combined"):
        await emails_tools.send_email(
            to="user@example.com",
            subject="",
            body="",
            forwarded_message_id="msg-forward",
            thread_id="thread-1",
        )


def test_html_to_plain_text_applies_explicit_length_cap():
    text = emails_tools.html_to_plain_text("<p>" + ("x" * 20) + "</p>", max_chars=5)

    assert text == "xxxxx..."


def test_html_to_plain_text_preserves_paragraph_structure():
    html = "<p>Please <b>confirm</b> the meeting.</p><p>Thanks,<br>Jordan</p>"
    text = emails_tools.html_to_plain_text(html)

    assert text == "Please confirm the meeting.\n\nThanks,\nJordan"


def test_html_to_plain_text_separates_adjacent_block_elements():
    html = "<ul><li>First point</li><li>Second point</li></ul>"
    text = emails_tools.html_to_plain_text(html)

    assert text == "First point Second point"


def test_html_to_plain_text_unlimited_when_max_chars_zero():
    body = "y" * 9000
    text = emails_tools.html_to_plain_text(f"<p>{body}</p>", max_chars=0)

    assert text == body


@pytest.mark.asyncio
async def test_get_thread_participants_rejects_repaired_identifiers(monkeypatch):
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not be called for invalid participants input")

    monkeypatch.setattr(emails_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="thread_id cannot contain surrounding whitespace"):
        await emails_tools.get_thread_participants(" thread-1 ")

    with pytest.raises(ToolError, match="sender_email cannot contain surrounding whitespace"):
        await emails_tools.get_thread_participants("thread-1", sender_email=" sender@example.com ")
