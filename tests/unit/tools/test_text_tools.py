from unittest.mock import Mock

import pytest

from framework.exceptions import ToolError
from tools.calls.phone import E164_PHONE_PATTERN
from tools.texting import text_tools

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


@pytest.fixture(autouse=True)
def enable_text_messages(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(text_tools.TEXT_MESSAGES_ENABLED_ENV, raising=False)
    monkeypatch.setattr(text_tools, "get_tenant_context", lambda: ("tenant-a", "user-a"))


def _schema_for(tool_func):
    return tool_func.get().input_schema_openai


async def test_send_text_message_schema_exposes_phone_and_body_bounds() -> None:
    schema = _schema_for(text_tools.send_text_message)

    assert schema["properties"]["to"]["minLength"] == 9
    assert schema["properties"]["to"]["pattern"] == E164_PHONE_PATTERN
    assert schema["properties"]["body"]["maxLength"] == text_tools.MAX_TEXT_BODY_CHARS


async def test_send_text_message_calls_graphql_and_returns_action_handle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}
    logger = Mock()
    monkeypatch.setattr(text_tools, "logger", logger)

    async def fake_execute_graphql(operation_name, query, variables, **kwargs):
        captured["operation_name"] = operation_name
        captured["query"] = query
        captured["variables"] = variables
        captured["kwargs"] = kwargs
        return {
            "sendTextMessage": {
                "success": True,
                "sid": "SM123",
                "status": "queued",
                "to": "+14155551234",
                "error": None,
            }
        }

    monkeypatch.setattr(text_tools, "execute_graphql", fake_execute_graphql)

    result = await text_tools.send_text_message(
        to="+14155551234",
        body="  Renewal looks healthy. ",
    )

    assert captured["operation_name"] == "SendTextMessage"
    assert captured["kwargs"]["tool_name"] == "send_text_message"
    assert captured["kwargs"]["prefer_internal_auth"] is True
    assert captured["variables"] == {
        "input": {
            "to": "+14155551234",
            "body": "Renewal looks healthy.",
        }
    }
    assert result == {
        "success": True,
        "sid": "SM123",
        "status": "queued",
        "to": "+***1234",
        "action_handle": {
            "kind": "text_message",
            "origin": "agent",
            "provider": "twilio",
            "sid": "SM123",
            "to": "+***1234",
        },
    }
    logger.info.assert_called_once_with(
        "Text message sent",
        event="texting.send_text_message.sent",
        data={
            "to_last4": "1234",
            "to_length": 12,
            "to": "+***1234",
            "sid": "SM123",
            "status": "queued",
        },
    )


async def test_send_text_message_respects_runtime_kill_switch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = Mock()
    monkeypatch.setattr(text_tools, "logger", logger)
    monkeypatch.setenv(text_tools.TEXT_MESSAGES_ENABLED_ENV, "false")

    async def fake_execute_graphql(*_args, **_kwargs):
        raise AssertionError("GraphQL should not run when text messages are disabled")

    monkeypatch.setattr(text_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match=text_tools.TEXT_MESSAGES_ENABLED_ENV) as exc_info:
        await text_tools.send_text_message(to="+14155551234", body="Hello")

    assert exc_info.value.error_type == "FEATURE_DISABLED"
    assert exc_info.value.is_retryable is False
    logger.warning.assert_called_once_with(
        "Text messaging is disabled",
        event="texting.send_text_message.disabled",
        data={
            "flag": text_tools.TEXT_MESSAGES_ENABLED_ENV,
            "error_type": "FEATURE_DISABLED",
        },
    )


async def test_send_text_message_requires_execution_context_before_graphql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(text_tools, "get_tenant_context", lambda: (None, "user-a"))

    async def fake_execute_graphql(*_args, **_kwargs):
        raise AssertionError("GraphQL should not run without tenant context")

    monkeypatch.setattr(text_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="tenant and user execution context") as exc_info:
        await text_tools.send_text_message(to="+14155551234", body="Hello")

    assert exc_info.value.error_type == "GRAPHQL_AUTH_ERROR"
    assert exc_info.value.is_retryable is False


async def test_send_text_message_rejects_bad_phone_before_graphql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = Mock()
    monkeypatch.setattr(text_tools, "logger", logger)

    async def fake_execute_graphql(*_args, **_kwargs):
        raise AssertionError("GraphQL should not run for invalid phone numbers")

    monkeypatch.setattr(text_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="E.164"):
        await text_tools.send_text_message(to="555-1234", body="Hello")
    logger.warning.assert_called_once_with(
        "Text message tool validation failed",
        event="texting.send_text_message.validation_failed",
        data={
            "to_type": "str",
            "to_last4": "1234",
            "to_length": 8,
            "body_type": "str",
            "body_length": 5,
            "error_type": "VALIDATION_ERROR",
        },
    )


async def test_send_text_message_rejects_long_body_before_graphql(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = Mock()
    monkeypatch.setattr(text_tools, "logger", logger)

    async def fake_execute_graphql(*_args, **_kwargs):
        raise AssertionError("GraphQL should not run for oversized text bodies")

    monkeypatch.setattr(text_tools, "execute_graphql", fake_execute_graphql)

    long_body = "x" * (text_tools.MAX_TEXT_BODY_CHARS + 1)
    with pytest.raises(ToolError, match=f"body cannot exceed {text_tools.MAX_TEXT_BODY_CHARS} characters"):
        await text_tools.send_text_message(to="+14155551234", body=long_body)
    logger.warning.assert_called_once_with(
        "Text message tool validation failed",
        event="texting.send_text_message.validation_failed",
        data={
            "to_type": "str",
            "to_last4": "1234",
            "to_length": 12,
            "body_type": "str",
            "body_length": text_tools.MAX_TEXT_BODY_CHARS + 1,
            "error_type": "VALIDATION_ERROR",
        },
    )


async def test_send_text_message_raises_provider_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = Mock()
    monkeypatch.setattr(text_tools, "logger", logger)

    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "sendTextMessage": {
                "success": False,
                "sid": None,
                "status": None,
                "to": "+14155551234",
                "error": "Twilio rejected the message authorization: Bearer abcdefghijklmnopqrst",
            }
        }

    monkeypatch.setattr(text_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="Twilio rejected the message authorization: \\[REDACTED\\]") as exc_info:
        await text_tools.send_text_message(to="+14155551234", body="Hello")
    assert exc_info.value.error_type == "TEXT_MESSAGE_PROVIDER_ERROR"
    assert exc_info.value.is_retryable is False
    logger.warning.assert_called_once_with(
        "Text message send failed",
        event="texting.send_text_message.failed",
        data={
            "to_last4": "1234",
            "to_length": 12,
            "error_type": "TEXT_MESSAGE_PROVIDER_ERROR",
            "error_message": "Failed to send text message: Twilio rejected the message authorization: [REDACTED]",
        },
    )


async def test_send_text_message_requires_sid_on_success(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = Mock()
    monkeypatch.setattr(text_tools, "logger", logger)

    async def fake_execute_graphql(*_args, **_kwargs):
        return {
            "sendTextMessage": {
                "success": True,
                "sid": None,
                "status": "queued",
                "to": "+14155551234",
                "error": None,
            }
        }

    monkeypatch.setattr(text_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="message sid") as exc_info:
        await text_tools.send_text_message(to="+14155551234", body="Hello")
    assert exc_info.value.error_type == "TEXT_MESSAGE_RESPONSE_ERROR"
    assert exc_info.value.is_retryable is False
    logger.warning.assert_called_once_with(
        "Text message send failed",
        event="texting.send_text_message.failed",
        data={
            "to_last4": "1234",
            "to_length": 12,
            "error_type": "TEXT_MESSAGE_RESPONSE_ERROR",
            "error_message": "Text message send response did not include a message sid",
        },
    )


async def test_send_text_message_reports_unexpected_payload_shape(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = Mock()
    monkeypatch.setattr(text_tools, "logger", logger)

    async def fake_execute_graphql(*_args, **_kwargs):
        return {"sendTextMessage": ["not", "a", "response"]}

    monkeypatch.setattr(text_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="unexpected sendTextMessage response") as exc_info:
        await text_tools.send_text_message(to="+14155551234", body="Hello")

    assert exc_info.value.error_type == "TEXT_MESSAGE_RESPONSE_ERROR"
    assert exc_info.value.details == {
        "payload_type": "list",
        "payload_preview": "['not', 'a', 'response']",
    }
    logger.warning.assert_called_once_with(
        "Text message send failed",
        event="texting.send_text_message.failed",
        data={
            "to_last4": "1234",
            "to_length": 12,
            "error_type": "TEXT_MESSAGE_RESPONSE_ERROR",
            "error_message": "Failed to send text message: unexpected sendTextMessage response",
        },
    )


async def test_send_text_message_logs_unexpected_send_errors(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logger = Mock()
    monkeypatch.setattr(text_tools, "logger", logger)

    async def fake_execute_graphql(*_args, **_kwargs):
        raise RuntimeError("network stack failed")

    monkeypatch.setattr(text_tools, "execute_graphql", fake_execute_graphql)

    with pytest.raises(ToolError, match="Failed to send text message") as exc_info:
        await text_tools.send_text_message(to="+14155551234", body="Hello")
    assert exc_info.value.error_type == "TEXT_MESSAGE_SEND_ERROR"
    assert exc_info.value.details == {
        "upstream_error_type": "RuntimeError",
        "upstream_error_message": "network stack failed",
    }
    logger.warning.assert_called_once_with(
        "Text message send failed",
        event="texting.send_text_message.failed",
        data={
            "to_last4": "1234",
            "to_length": 12,
            "error_type": "RuntimeError",
            "error_message": "network stack failed",
        },
    )
