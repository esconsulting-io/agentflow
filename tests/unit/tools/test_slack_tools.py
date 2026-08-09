import pytest

from framework.context.tool_context import clear_context, set_bearer_token
from framework.exceptions import ToolError
from framework.integrations.shared_provider import (
    SharedIntegrationActionRequest,
    SharedIntegrationActionResult,
    SharedIntegrationGrantRequest,
    SharedIntegrationGrantResult,
    shared_integration_provider_registry,
)
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture
from tools.slack import slack_tools

pytestmark = [pytest.mark.mock_only, pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def slack_auth_context():
    clear_context()
    set_bearer_token("test-bearer")
    yield
    clear_context()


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


async def test_slack_tools_declare_slack_integration_dependencies() -> None:
    expected_capabilities = {
        "list_slack_channels": "channels_read",
        "find_slack_users": "users_read",
        "get_slack_channel_history": "message_history",
        "get_slack_thread_replies": "message_history",
        "post_meeting_notes_to_slack": "message_send",
        "send_slack_message": "message_send",
        "add_slack_reaction": "reactions_write",
        "send_slack_dm": "message_send",
        "search_slack_messages": "message_search",
    }

    for tool_func_name, capability in expected_capabilities.items():
        tool_instance = getattr(slack_tools, tool_func_name).get()
        assert len(tool_instance.integration_dependencies) == 1
        dependency = tool_instance.integration_dependencies[0]
        assert dependency.provider_id == slack_tools.SLACK_APP_INTEGRATION_ID
        assert dependency.capability == capability
        assert dependency.required is True


async def test_slack_tool_schemas_expose_bounds_patterns_and_split_reaction_tool() -> None:
    channels_schema = _schema_for(slack_tools.list_slack_channels)
    assert channels_schema["properties"]["limit"]["maximum"] == slack_tools.MAX_SLACK_CHANNEL_LIMIT
    assert "integration_uuid" not in channels_schema["properties"]

    history_schema = _schema_for(slack_tools.get_slack_channel_history)
    assert history_schema["properties"]["limit"]["maximum"] == slack_tools.MAX_SLACK_HISTORY_LIMIT
    # ``channel_id`` carries the prefix pattern at the Pydantic-type level
    # so the LLM sees it in the input schema and can self-correct without
    # waiting for a runtime validator to reject.
    assert history_schema["properties"]["channel_id"]["pattern"] == "^[CDG]"
    oldest_schema = _schema_branch(history_schema, "oldest", "string")
    assert oldest_schema["pattern"] == slack_tools.SLACK_TS_PATTERN
    assert oldest_schema["minLength"] == 1
    assert oldest_schema["maxLength"] == slack_tools.MAX_SLACK_TS_CHARS
    assert history_schema["properties"]["inclusive"]["type"] == "boolean"

    send_schema = _schema_for(slack_tools.send_slack_message)
    assert send_schema["properties"]["channel_id"]["pattern"] == "^[CDG]"
    assert "action" not in send_schema["properties"]
    assert "reaction_emoji" not in send_schema["properties"]
    assert "message_ts" not in send_schema["properties"]
    assert "integration_uuid" not in send_schema["properties"]
    file_ids_schema = _schema_branch(send_schema, "file_ids", "array")
    assert file_ids_schema["minItems"] == 1
    assert file_ids_schema["maxItems"] == slack_tools.MAX_SLACK_FILE_IDS

    reaction_schema = _schema_for(slack_tools.add_slack_reaction)
    assert reaction_schema["properties"]["channel_id"]["pattern"] == "^[CDG]"
    assert reaction_schema["properties"]["message_ts"]["pattern"] == slack_tools.SLACK_TS_PATTERN
    assert reaction_schema["properties"]["emoji"]["maxLength"] == slack_tools.MAX_SLACK_REACTION_CHARS

    search_schema = _schema_for(slack_tools.search_slack_messages)
    assert search_schema["properties"]["count"]["maximum"] == slack_tools.MAX_SLACK_SEARCH_LIMIT
    assert search_schema["properties"]["sort"]["enum"] == ["timestamp", "score"]


async def test_list_slack_channels_description_routes_user_ids_only_to_dm_tool() -> None:
    description = slack_tools.list_slack_channels.get().description

    assert "use find_slack_users, then send_slack_dm with the returned user ID" in description
    assert "send_slack_message" not in description
    assert _schema_for(slack_tools.send_slack_message)["properties"]["channel_id"]["pattern"] == "^[CDG]"
    assert _schema_for(slack_tools.send_slack_dm)["properties"]["user_id"]["pattern"] == "^[UW]"


async def test_slack_tools_require_user_auth_context_before_graphql(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_context()

    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not run without Slack auth context")

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="require user authentication context"):
        await slack_tools.list_slack_channels()


async def test_list_slack_channels_requires_api_conversation_type(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        assert operation_name == "SlackConversations"
        return {"slackConversations": [{"id": "C123", "name": "general", "is_private": False}]}

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="missing conversation_type"):
        await slack_tools.list_slack_channels()


async def test_list_slack_channels_rejects_unsupported_conversation_type(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        assert operation_name == "SlackConversations"
        return {
            "slackConversations": [
                {
                    "id": "C123",
                    "name": "general",
                    "conversation_type": "channel",
                    "is_private": False,
                }
            ]
        }

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="unsupported conversation_type"):
        await slack_tools.list_slack_channels()


async def test_list_slack_channels_uses_api_conversation_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        captured["operation_name"] = operation_name
        captured["query"] = query
        captured["variables"] = variables
        return {
            "slackConversations": [
                {
                    "id": "C123",
                    "name": "general",
                    "conversation_type": "public_channel",
                    "is_private": False,
                    "is_member": True,
                }
            ]
        }

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    result = await slack_tools.list_slack_channels(query="general")

    assert captured["operation_name"] == "SlackConversations"
    assert "integrationUuid" not in captured["query"]
    assert "teamId" not in captured["query"]
    assert captured["variables"] == {"includeDirectMessages": True}
    assert result == {
        "channels": [
            {
                "id": "C123",
                "name": "general",
                "conversation_type": "public_channel",
                "dm_user_id": None,
                "is_private": False,
                "is_member": True,
            }
        ],
    }


async def test_list_slack_channels_person_name_query_does_not_match_channel_catalog(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        return {
            "slackConversations": [
                {
                    "id": "C123",
                    "name": "engineering",
                    "conversation_type": "public_channel",
                    "is_private": False,
                    "is_member": True,
                }
            ]
        }

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    result = await slack_tools.list_slack_channels(query="Shane")

    assert result == {"channels": []}


async def test_list_slack_channels_query_matches_title_only(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        return {
            "slackConversations": [
                {
                    "id": "C123",
                    "name": "engineering",
                    "conversation_type": "public_channel",
                    "dm_user_id": "U999",
                    "is_private": False,
                    "is_member": True,
                }
            ]
        }

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    # id / conversation_type / dm_user_id must not count as query matches
    for miss in ("C123", "public_channel", "U999"):
        result = await slack_tools.list_slack_channels(query=miss)
        assert result["channels"] == [], miss

    hit = await slack_tools.list_slack_channels(query="engin")
    assert [channel["name"] for channel in hit["channels"]] == ["engineering"]


async def test_list_slack_channels_can_route_through_shared_action(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    action_requests: list[SharedIntegrationActionRequest] = []
    set_full_context_fixture(
        bearer_token="test-bearer",
        tenant_id="tenant-1",
        user_id=canonical_test_user_id("user-1"),
    )

    class _Provider:
        async def execute_action(self, request: SharedIntegrationActionRequest) -> SharedIntegrationActionResult:
            action_requests.append(request)
            return SharedIntegrationActionResult(
                ok=True,
                data={
                    "slackConversations": [
                        {
                            "id": "C123",
                            "name": "general",
                            "conversation_type": "public_channel",
                            "is_private": False,
                            "is_member": True,
                        }
                    ]
                },
                owner_platform="customer-platform",
                error=None,
                reason_code=None,
            )

        async def resolve_grants(self, request: SharedIntegrationGrantRequest) -> SharedIntegrationGrantResult:
            return SharedIntegrationGrantResult(grants=())

    monkeypatch.setattr(slack_tools, "AGENTFLOW_SHARED_INTEGRATION_ACTIONS_ENABLED", True)
    snapshot = shared_integration_provider_registry.snapshot()
    shared_integration_provider_registry.restore(_Provider())
    try:
        result = await slack_tools.list_slack_channels(query="general")
    finally:
        shared_integration_provider_registry.restore(snapshot)

    assert len(action_requests) == 1
    request = action_requests[0]
    assert (request.provider_id, request.capability, request.action) == (
        "slack",
        "channels_read",
        "slack.conversations.list",
    )
    assert request.payload == {"includeDirectMessages": True}
    assert (request.consumer.platform, request.consumer.surface) == ("agentflow", "tool_runtime")
    assert (request.subject.tenant_id, request.subject.user_id) == ("tenant-1", "user-1")
    assert request.tool_name == "list_slack_channels"
    assert result == {
        "channels": [
            {
                "id": "C123",
                "name": "general",
                "conversation_type": "public_channel",
                "dm_user_id": None,
                "is_private": False,
                "is_member": True,
            }
        ],
    }


async def test_search_slack_messages_routes_shared_action_and_returns_result_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def fake_execute_shared_integration_action(**kwargs):
        captured.update(kwargs)
        return {
            "slackSearchMessages": {
                "total": 1,
                "messages": [{}],
                "next_cursor": None,
            }
        }

    monkeypatch.setattr(slack_tools, "AGENTFLOW_SHARED_INTEGRATION_ACTIONS_ENABLED", True)
    monkeypatch.setattr(slack_tools, "execute_shared_integration_action", fake_execute_shared_integration_action)

    result = await slack_tools.search_slack_messages(query="release", count=20)

    assert {key: captured[key] for key in ("provider_id", "capability", "action", "payload", "tool_name")} == {
        "provider_id": "slack",
        "capability": "message_search",
        "action": "slack.messages.search",
        "payload": {
            "query": "release",
            "count": 20,
            "sort": "timestamp",
            "sortDir": "desc",
        },
        "tool_name": "search_slack_messages",
    }
    assert result["total"] == 1
    assert len(result["messages"]) == 1


async def test_find_slack_users_uses_api_user_contract(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        captured["operation_name"] = operation_name
        captured["variables"] = variables
        return {
            "slackUsers": [
                {
                    "id": "U123",
                    "name": "jane",
                    "display_name": "Jane",
                    "real_name": "Jane Doe",
                    "email": "jane@example.com",
                    "is_bot": False,
                    "is_deleted": False,
                }
            ]
        }

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    result = await slack_tools.find_slack_users(query="jane")

    assert captured["operation_name"] == "SlackUsers"
    assert captured["variables"] == {"query": "jane", "limit": 10}
    assert result == [
        {
            "id": "U123",
            "display_name": "Jane",
            "real_name": "Jane Doe",
            "name": "jane",
            "email": "jane@example.com",
            "is_bot": False,
            "is_deleted": False,
        }
    ]


async def test_find_slack_users_rejects_padded_query(monkeypatch: pytest.MonkeyPatch) -> None:
    """Prod hygiene: do not silently trim padded queries — exact contract only."""

    async def fake_execute_graphql(*_args, **_kwargs):
        raise AssertionError("GraphQL must not run for padded query")

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="leading/trailing whitespace"):
        await slack_tools.find_slack_users(query=" Shane ")


async def test_find_slack_users_empty_miss_is_exact_list(monkeypatch: pytest.MonkeyPatch) -> None:
    """Empty search is exact [] — no coaching hint soft-repair (observed LLM Obs miss shape)."""
    captured: dict[str, object] = {}

    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        captured["variables"] = variables
        return {"slackUsers": []}

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    result = await slack_tools.find_slack_users(query="Shane Zarechian")

    assert captured["variables"] == {"query": "Shane Zarechian", "limit": 10}
    assert result == []


async def test_send_slack_message_passes_scheduled_at_and_returns_schedule_metadata(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    async def fake_execute_graphql(
        operation_name: str,
        query: str,
        variables: dict[str, object],
        tool_name: str,
    ) -> dict[str, object]:
        captured["operation_name"] = operation_name
        captured["query"] = query
        captured["variables"] = variables
        captured["tool_name"] = tool_name
        return {
            "sendSlackMessage": {
                "ok": True,
                "ts": None,
                "channel": "C123",
                "scheduled": True,
                "scheduled_message_id": "Q123",
                "scheduledAt": "2099-03-07T19:22:14Z",
                "error": None,
            }
        }

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    result = await slack_tools.send_slack_message(
        channel_id="C123",
        text="Schedule this follow-up",
        thread_ts="1737678000.123456",
        scheduled_at="2099-03-07T14:22:14-05:00",
    )

    assert captured["operation_name"] == "SendSlackMessage"
    assert captured["tool_name"] == "send_slack_message"
    variables = captured["variables"]["input"]
    assert variables["channel"] == "C123"
    assert variables["text"] == "Schedule this follow-up"
    assert variables["thread_ts"] == "1737678000.123456"
    assert variables["scheduledAt"] == "2099-03-07T19:22:14Z"
    assert result["success"] is True
    assert result["conversation_id"] == "C123"
    assert result["scheduled"] is True
    assert result["scheduled_message_id"] == "Q123"
    assert result["scheduled_at"] == "2099-03-07T19:22:14Z"
    assert result["action_handle"] == {
        "kind": "slack_message",
        "origin": "agent",
        "provider": "slack",
        "conversation_id": "C123",
        "ts": None,
        "thread_ts": "1737678000.123456",
        "scheduled": True,
        "scheduled_message_id": "Q123",
        "scheduled_at": "2099-03-07T19:22:14Z",
    }


async def test_send_slack_message_preserves_free_text_whitespace(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        captured["variables"] = variables
        return {
            "sendSlackMessage": {
                "ok": True,
                "ts": "1737678000.123456",
                "channel": "C123",
                "scheduled": False,
            }
        }

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    result = await slack_tools.send_slack_message(channel_id="C123", text="  Hello\n")

    assert captured["variables"]["input"]["text"] == "  Hello\n"
    assert result["text"] == "  Hello\n"
    assert result["action_handle"]["ts"] == "1737678000.123456"
    assert result["action_handle"]["thread_ts"] == "1737678000.123456"


async def test_send_slack_upload_returns_threadable_message_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    operations: list[str] = []

    async def fake_resolve_file_attachments(file_ids, *, tool_name):
        assert file_ids == ["file-1"]
        assert tool_name == "send_slack_message"
        return [
            {
                "name": "report.pdf",
                "contentBase64": "cGRm",
                "contentType": "application/pdf",
            }
        ]

    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        operations.append(operation_name)
        assert tool_name == "send_slack_message"
        if operation_name == "SlackUploadFile":
            assert variables["input"]["channel"] == "C123"
            assert variables["input"]["threadTs"] == "1737678000.000001"
            assert variables["input"]["initialComment"] == "See attached"
            return {
                "slackUploadFile": {
                    "ok": True,
                    "file": {"id": "F123", "name": "report.pdf", "permalink": "https://files.example/F123"},
                }
            }
        if operation_name == "SlackThreadReplies":
            assert variables == {"channel": "C123", "thread_ts": "1737678000.000001", "limit": 20}
            return {
                "slackThreadReplies": {
                    "conversation_id": "C123",
                    "thread_ts": "1737678000.000001",
                    "messages": [
                        {
                            "ts": "1737678000.123456",
                            "thread_ts": "1737678000.000001",
                            "text": "See attached",
                            "files": [{"id": "F123", "name": "report.pdf"}],
                        }
                    ],
                }
            }
        raise AssertionError(f"Unexpected operation: {operation_name}")

    monkeypatch.setattr(slack_tools, "resolve_file_attachments", fake_resolve_file_attachments)
    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    result = await slack_tools.send_slack_message(
        channel_id="C123",
        text="See attached",
        thread_ts="1737678000.000001",
        file_ids=["file-1"],
    )

    assert operations == ["SlackUploadFile", "SlackThreadReplies"]
    assert result == {
        "success": True,
        "conversation_id": "C123",
        "ts": "1737678000.123456",
        "thread_ts": "1737678000.000001",
        "text": "See attached",
        "files": [{"file_id": "F123", "name": "report.pdf", "permalink": "https://files.example/F123"}],
        "action_handle": {
            "kind": "slack_message",
            "origin": "agent",
            "provider": "slack",
            "conversation_id": "C123",
            "ts": "1737678000.123456",
            "thread_ts": "1737678000.000001",
            "scheduled": False,
        },
    }


async def test_post_meeting_notes_to_slack_returns_posted_message_handle(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        assert tool_name == "post_meeting_notes_to_slack"
        if operation_name == "PostNoteToSlack":
            assert variables == {"input": {"noteUuid": "note-1", "channel": "C123", "body": "Summary body"}}
            return {"postNoteToSlack": {"note": {"uuid": "note-1", "name": "Weekly review"}}}
        if operation_name == "SlackChannelHistory":
            return {
                "slackChannelHistory": {
                    "conversation_id": "C123",
                    "messages": [{"ts": "1737678000.123456", "text": "Summary body"}],
                }
            }
        raise AssertionError(f"Unexpected operation: {operation_name}")

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    result = await slack_tools.post_meeting_notes_to_slack(
        note_uuid="note-1",
        channel_id="C123",
        body="Summary body",
    )

    assert result == {
        "success": True,
        "conversation_id": "C123",
        "ts": "1737678000.123456",
        "thread_ts": "1737678000.123456",
        "text": "Summary body",
        "note_uuid": "note-1",
        "note": {"uuid": "note-1", "name": "Weekly review"},
        "action_handle": {
            "kind": "slack_message",
            "origin": "agent",
            "provider": "slack",
            "conversation_id": "C123",
            "ts": "1737678000.123456",
            "thread_ts": "1737678000.123456",
            "scheduled": False,
        },
    }


async def test_post_meeting_notes_ignores_substring_history_match(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        if operation_name == "PostNoteToSlack":
            return {"postNoteToSlack": {"note": {"uuid": "note-1", "name": "Hi"}}}
        if operation_name == "SlackChannelHistory":
            return {
                "slackChannelHistory": {
                    "conversation_id": "C123",
                    "messages": [
                        {"ts": "1737678000.000001", "text": "Ship this Hi later"},
                        {"ts": "1737678000.123456", "text": "Hi team"},
                    ],
                }
            }
        raise AssertionError(f"Unexpected operation: {operation_name}")

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    result = await slack_tools.post_meeting_notes_to_slack(note_uuid="note-1", channel_id="C123")

    assert result["ts"] == "1737678000.123456"


async def test_post_meeting_notes_skips_history_match_with_invalid_ts(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        if operation_name == "PostNoteToSlack":
            return {"postNoteToSlack": {"note": {"uuid": "note-1", "name": "Weekly review"}}}
        if operation_name == "SlackChannelHistory":
            return {
                "slackChannelHistory": {
                    "conversation_id": "C123",
                    "messages": [
                        {"ts": "not-a-ts", "text": "Weekly review"},
                        {"ts": "1737678000.123456", "text": "Weekly review"},
                    ],
                }
            }
        raise AssertionError(f"Unexpected operation: {operation_name}")

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    result = await slack_tools.post_meeting_notes_to_slack(note_uuid="note-1", channel_id="C123")

    assert result["ts"] == "1737678000.123456"


async def test_post_meeting_notes_distinguishes_history_verification_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        if operation_name == "PostNoteToSlack":
            return {"postNoteToSlack": {"note": {"uuid": "note-1", "name": "Weekly review"}}}
        if operation_name == "SlackChannelHistory":
            raise ToolError("history unavailable", tool_name=tool_name, error_type="SlackHistoryUnavailable")
        raise AssertionError(f"Unexpected operation: {operation_name}")

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError) as exc_info:
        await slack_tools.post_meeting_notes_to_slack(note_uuid="note-1", channel_id="C123")

    assert exc_info.value.error_type == "SlackPostVerificationError"
    assert exc_info.value.is_retryable is False
    assert "do not retry the post" in exc_info.value.message
    assert exc_info.value.details == {
        "verification_error_type": "SlackHistoryUnavailable",
        "verification_error": "history unavailable",
    }


@pytest.mark.asyncio
async def test_send_slack_message_rejects_channel_name() -> None:
    # ``channel_id`` has ``pattern=r'^[CDG]'`` on the Pydantic type, so the
    # framework's input validation rejects bare channel names before the tool
    # body runs. The constraint surfaces in the LLM's input schema, so the LLM
    # can self-correct without a runtime round trip.
    with pytest.raises(ToolError, match=r"pattern '\^\[CDG\]'"):
        slack_tools.send_slack_message.get().validate_parameters({"channel_id": "general", "text": "Hello"})


async def test_send_slack_message_rejects_hash_prefixed_channel() -> None:
    with pytest.raises(ToolError, match=r"pattern '\^\[CDG\]'"):
        slack_tools.send_slack_message.get().validate_parameters({"channel_id": "#general", "text": "Hello"})


async def test_send_slack_message_rejects_user_id_for_channel() -> None:
    """1:1 DMs must go through send_slack_dm, not send_slack_message."""
    with pytest.raises(ToolError, match=r"pattern '\^\[CDG\]'"):
        slack_tools.send_slack_message.get().validate_parameters({"channel_id": "U123ABC", "text": "Hello"})


async def test_send_slack_message_rejects_channel_whitespace() -> None:
    # A leading space doesn't match ``^[CDG]``, so the same pattern that gates
    # bad prefixes also blocks surrounding whitespace.
    with pytest.raises(ToolError, match=r"pattern '\^\[CDG\]'"):
        slack_tools.send_slack_message.get().validate_parameters({"channel_id": " C123 ", "text": "Hello"})


async def test_get_channel_history_rejects_oversized_timestamp_before_graphql(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_execute_graphql(*args, **kwargs):
        raise AssertionError("GraphQL should not run for oversized timestamps")

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match=f"oldest cannot exceed {slack_tools.MAX_SLACK_TS_CHARS} characters"):
        await slack_tools.get_slack_channel_history(
            channel_id="C123",
            oldest="1" * (slack_tools.MAX_SLACK_TS_CHARS + 1),
        )
    with pytest.raises(ToolError, match="surrounding whitespace"):
        await slack_tools.get_slack_channel_history(
            channel_id="C123",
            oldest=" 1737678000.123456 ",
        )


async def test_get_channel_history_can_fetch_an_exact_timestamp(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        captured.update(operation_name=operation_name, query=query, variables=variables, tool_name=tool_name)
        return {
            "slackChannelHistory": {
                "conversation_id": "C123",
                "thread_ts": None,
                "messages": [{"ts": "1737678000.123456", "text": "Exact message"}],
                "has_more": False,
                "next_cursor": None,
            }
        }

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    result = await slack_tools.get_slack_channel_history(
        channel_id="C123",
        limit=1,
        oldest="1737678000.123456",
        latest="1737678000.123456",
        inclusive=True,
    )

    assert captured["operation_name"] == "SlackChannelHistory"
    assert "$inclusive: Boolean" in captured["query"]
    assert captured["variables"] == {
        "channel": "C123",
        "limit": 1,
        "oldest": "1737678000.123456",
        "latest": "1737678000.123456",
        "inclusive": True,
    }
    assert result["messages"] == [{"ts": "1737678000.123456", "text": "Exact message"}]


async def test_send_slack_message_rejects_scheduled_at_without_timezone() -> None:
    with pytest.raises(ToolError, match="scheduled_at must include a timezone offset or Z"):
        await slack_tools.send_slack_message(
            channel_id="C123",
            text="Hello",
            scheduled_at="2026-03-07T14:22:14",
        )


async def test_send_slack_message_rejects_past_scheduled_at() -> None:
    with pytest.raises(ToolError, match="scheduled_at must be in the future"):
        await slack_tools.send_slack_message(
            channel_id="C123",
            text="Hello",
            scheduled_at="2020-03-07T14:22:14Z",
        )


async def test_send_slack_message_rejects_scheduled_at_whitespace() -> None:
    with pytest.raises(ToolError, match="scheduled_at cannot contain surrounding whitespace"):
        await slack_tools.send_slack_message(
            channel_id="C123",
            text="Hello",
            scheduled_at=" 2026-03-07T14:22:14Z ",
        )


async def test_add_slack_reaction_rejects_colon_wrapped_emoji() -> None:
    with pytest.raises(ToolError, match="without colons"):
        await slack_tools.add_slack_reaction(
            channel_id="C123",
            message_ts="1737678000.123456",
            emoji=":thumbsup:",
        )


async def test_add_slack_reaction_rejects_emoji_whitespace() -> None:
    with pytest.raises(ToolError, match="emoji cannot contain whitespace"):
        await slack_tools.add_slack_reaction(
            channel_id="C123",
            message_ts="1737678000.123456",
            emoji="thumbs up",
        )


async def test_add_slack_reaction_calls_graphql(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        captured["operation_name"] = operation_name
        captured["query"] = query
        captured["variables"] = variables
        captured["tool_name"] = tool_name
        return {"slackAddReaction": {"ok": True}}

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    result = await slack_tools.add_slack_reaction(
        channel_id="C123",
        message_ts="1737678000.123456",
        emoji="thumbsup",
    )

    assert captured["operation_name"] == "SlackAddReaction"
    assert captured["tool_name"] == "add_slack_reaction"
    assert captured["variables"] == {"input": {"channel": "C123", "name": "thumbsup", "timestamp": "1737678000.123456"}}
    assert result == {
        "success": True,
        "conversation_id": "C123",
        "reaction": "thumbsup",
        "message_ts": "1737678000.123456",
    }


async def test_send_slack_message_requires_text_or_files() -> None:
    with pytest.raises(ToolError, match="text is required unless file_ids are provided"):
        await slack_tools.send_slack_message(
            channel_id="C123",
        )


async def test_send_slack_message_rejects_duplicate_file_ids_before_resolving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_resolve_file_attachments(*args, **kwargs):
        raise AssertionError("File attachment resolution should not run for duplicate file IDs")

    monkeypatch.setattr(slack_tools, "resolve_file_attachments", fake_resolve_file_attachments)

    with pytest.raises(ToolError, match="duplicate file ID"):
        await slack_tools.send_slack_message(
            channel_id="C123",
            file_ids=["file-1", "file-1"],
        )
    with pytest.raises(ToolError, match="at least one file ID"):
        await slack_tools.send_slack_message(
            channel_id="C123",
            file_ids=[],
        )
    with pytest.raises(ToolError, match="surrounding whitespace"):
        await slack_tools.send_slack_message(
            channel_id="C123",
            file_ids=[" file-1 "],
        )


async def test_send_slack_message_rejects_oversized_file_ids_before_resolving(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def fake_resolve_file_attachments(*args, **kwargs):
        raise AssertionError("File attachment resolution should not run for invalid file IDs")

    monkeypatch.setattr(slack_tools, "resolve_file_attachments", fake_resolve_file_attachments)

    with pytest.raises(ToolError, match="file_ids\\[\\] cannot exceed"):
        await slack_tools.send_slack_message(
            channel_id="C123",
            file_ids=["f" * (slack_tools.MAX_SLACK_FILE_ID_CHARS + 1)],
        )


async def test_send_slack_message_upload_failure_reports_partial_uploads(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_resolve_file_attachments(file_ids, *, tool_name):
        assert file_ids == ["file-1", "file-2"]
        assert tool_name == "send_slack_message"
        return [
            {"name": "one.txt", "contentBase64": "b25l", "contentType": "text/plain"},
            {"name": "two.txt", "contentBase64": "dHdv", "contentType": "text/plain"},
        ]

    calls = 0

    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        nonlocal calls
        calls += 1
        if calls == 1:
            return {"slackUploadFile": {"ok": True, "file": {"id": "F1", "name": "one.txt"}}}
        return {
            "slackUploadFile": {
                "ok": False,
                "error": "quota_exceeded authorization: Bearer abcdefghijklmnopqrst",
            }
        }

    monkeypatch.setattr(slack_tools, "resolve_file_attachments", fake_resolve_file_attachments)
    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="after 1 successful upload.*authorization: \\[REDACTED\\]") as exc_info:
        await slack_tools.send_slack_message(
            channel_id="C123",
            file_ids=["file-1", "file-2"],
        )

    assert exc_info.value.details["uploaded_files"] == [{"file_id": "F1", "name": "one.txt"}]


async def test_post_meeting_notes_omits_body_when_not_provided(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        if operation_name == "PostNoteToSlack":
            captured["variables"] = variables
            return {"postNoteToSlack": {"note": {"uuid": "note-1", "name": "QBR"}}}
        if operation_name == "SlackChannelHistory":
            return {
                "slackChannelHistory": {
                    "conversation_id": "C123",
                    "messages": [{"ts": "1737678000.123456", "text": "QBR"}],
                }
            }
        raise AssertionError(f"Unexpected operation: {operation_name}")

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    result = await slack_tools.post_meeting_notes_to_slack(note_uuid="note-1", channel_id="C123")

    assert result["note_uuid"] == "note-1"
    assert result["ts"] == "1737678000.123456"
    assert result["action_handle"]["ts"] == "1737678000.123456"
    assert captured["variables"]["input"] == {"noteUuid": "note-1", "channel": "C123"}


async def test_post_meeting_notes_rejects_channel_name() -> None:
    with pytest.raises(ToolError, match=r"pattern '\^\[CDG\]'"):
        slack_tools.post_meeting_notes_to_slack.get().validate_parameters(
            {"note_uuid": "note-1", "channel_id": "general"}
        )


async def test_slack_history_returns_compact_bounded_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        assert variables["limit"] == slack_tools.MAX_SLACK_HISTORY_LIMIT
        return {
            "slackChannelHistory": {
                "conversation_id": "C123",
                "messages": [
                    {
                        "ts": "1737678000.123456",
                        "text": "x" * (slack_tools.MAX_SLACK_RESULT_TEXT_CHARS + 10),
                        "user": "U123",
                        "blocks": [{"type": "section", "text": {"text": "huge"}}],
                        "attachments": [
                            {
                                "title": "Deploy notes",
                                "text": "Attachment context",
                                "fallback": "Legacy duplicate fallback",
                                "author_name": "Release Bot",
                            }
                        ],
                        "files": [
                            {
                                "id": "F123",
                                "name": "screen.png",
                                "thumb_data_url": "data:image/png;base64,secret",
                                "url_private": "https://private.example/file",
                            }
                        ],
                    },
                    {
                        "ts": "1737678001.123456",
                        "text": "Short message",
                        "files": None,
                        "attachments": None,
                        "reactions": None,
                    },
                ],
            }
        }

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    result = await slack_tools.get_slack_channel_history(
        channel_id="C123",
        limit=slack_tools.MAX_SLACK_HISTORY_LIMIT,
    )

    message = result["messages"][0]
    assert "blocks" not in message
    assert "text_truncated" not in message
    assert message["text"] == "x" * slack_tools.MAX_SLACK_RESULT_TEXT_CHARS + "..."
    assert message["attachments"] == [
        {"title": "Deploy notes", "text": "Attachment context", "author_name": "Release Bot"}
    ]
    assert message["files"] == [{"id": "F123", "name": "screen.png"}]
    assert result["messages"][1] == {"ts": "1737678001.123456", "text": "Short message"}


async def test_send_slack_dm_sends_to_user_id(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        captured["operation_name"] = operation_name
        captured["variables"] = variables
        captured["tool_name"] = tool_name
        return {
            "sendSlackMessage": {
                "ok": True,
                "ts": "1737678000.123456",
                "channel": "D789",
                "scheduled": False,
            }
        }

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    result = await slack_tools.send_slack_dm(user_id="U1234567", text="Hi there")

    assert captured["operation_name"] == "SendSlackMessage"
    assert captured["tool_name"] == "send_slack_dm"
    assert captured["variables"]["input"]["channel"] == "U1234567"
    assert captured["variables"]["input"]["text"] == "Hi there"
    assert result["success"] is True
    assert result["conversation_id"] == "D789"


async def test_slack_user_id_type_enforces_pattern() -> None:
    """``SlackUserId`` carries ``pattern=r'^[UW]'`` at the Pydantic type level so
    any tool that exposes a user-id parameter through the LLM schema gets the
    constraint enforced — a channel ID (``C123``) is rejected as a stand-in for
    a user id."""
    from pydantic import BaseModel, ValidationError

    class _M(BaseModel):
        uid: slack_tools.SlackUserId

    _M(uid="U1234567")  # OK
    _M(uid="W1234567")  # OK
    with pytest.raises(ValidationError, match=r"pattern '\^\[UW\]'"):
        _M(uid="C123")


async def test_send_slack_dm_rejects_blank_text() -> None:
    with pytest.raises(ToolError, match="text is required"):
        await slack_tools.send_slack_dm(user_id="U123", text="")


async def test_send_slack_dm_accepts_scheduled_at(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, object] = {}

    async def fake_execute_graphql(operation_name, query, variables, tool_name):
        captured["variables"] = variables
        return {
            "sendSlackMessage": {
                "ok": True,
                "ts": None,
                "channel": "D789",
                "scheduled": True,
                "scheduled_message_id": "Q42",
                "scheduledAt": "2099-03-07T19:22:14Z",
            }
        }

    monkeypatch.setattr(slack_tools, "execute_graphql", fake_execute_graphql)

    result = await slack_tools.send_slack_dm(
        user_id="U1234567",
        text="Ping",
        scheduled_at="2099-03-07T14:22:14-05:00",
    )

    assert captured["variables"]["input"]["scheduledAt"] == "2099-03-07T19:22:14Z"
    assert result["scheduled"] is True
    assert result["scheduled_message_id"] == "Q42"
