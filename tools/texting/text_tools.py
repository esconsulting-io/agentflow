"""GraphQL-backed text messaging tools."""

from __future__ import annotations

import os
from typing import Annotated, Any

from pydantic import Field

from config.settings import MAIN_AGENT_NAME
from framework.base_client import depends_on_client
from framework.context.tool_context import get_tenant_context
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import mask_phone_number, redact_text
from framework.utils.graphql_helper import execute_graphql, extract_graphql_payload
from framework.utils.validation import require_non_empty_str_tool
from tools.calls.phone import E164_PHONE_PATTERN, normalize_phone_number

MAX_TEXT_BODY_CHARS = 1600
TEXT_MESSAGES_ENABLED_ENV = "AGENTFLOW_TEXT_MESSAGES_ENABLED"
TEXT_MESSAGES_DISABLED_VALUES = {"0", "false", "no", "off"}
logger = get_logger()

TextRecipient = Annotated[
    str,
    Field(
        min_length=9,
        max_length=16,
        pattern=E164_PHONE_PATTERN,
        description="Recipient phone number in E.164 format, for example +14155551234.",
    ),
]
TextBody = Annotated[
    str,
    Field(
        min_length=1,
        max_length=MAX_TEXT_BODY_CHARS,
        description="Text message body. Keep it concise.",
    ),
]

SEND_TEXT_MESSAGE_MUTATION = """
mutation SendTextMessage($input: SendTextMessageInput!) {
  sendTextMessage(input: $input) {
    success
    sid
    status
    to
    error
  }
}
"""


def _recipient_log_data(recipient: str) -> dict[str, Any]:
    return {
        "to_last4": recipient[-4:] if len(recipient) >= 4 else "",
        "to_length": len(recipient),
    }


def _text_messages_enabled() -> bool:
    raw = os.getenv(TEXT_MESSAGES_ENABLED_ENV)
    if raw is None:
        return True
    return raw.strip().lower() not in TEXT_MESSAGES_DISABLED_VALUES


def _validation_log_data(to: Any, body: Any) -> dict[str, Any]:
    recipient = to if isinstance(to, str) else ""
    body_text = body if isinstance(body, str) else ""
    return {
        "to_type": type(to).__name__,
        "to_last4": recipient.strip()[-4:] if len(recipient.strip()) >= 4 else "",
        "to_length": len(recipient) if isinstance(to, str) else None,
        "body_type": type(body).__name__,
        "body_length": len(body_text) if isinstance(body, str) else None,
    }


def _unexpected_text_message_payload_error(payload: Any, *, tool_name: str) -> ToolError:
    payload_preview = redact_text(str(payload), max_chars=300)
    return ToolError(
        "Failed to send text message: unexpected sendTextMessage response",
        tool_name=tool_name,
        details={
            "payload_type": type(payload).__name__,
            "payload_preview": payload_preview,
        },
        error_type="TEXT_MESSAGE_RESPONSE_ERROR",
    )


@depends_on_client("graphql")
@tool(
    agent=MAIN_AGENT_NAME,
    name="send_text_message",
    label="Send Text Message",
    description="Send a text message to an E.164 phone number through the Syncly API.",
    tags=["text", "sms", "message", "send", "graphql"],
    group="Text Messages",
    icon="phone",
    source_type="twilio",
    require_approval=True,
    auth="internal",
)
async def send_text_message(to: TextRecipient, body: TextBody) -> dict[str, Any]:
    """Send a text message through the Syncly API."""

    tool_name = "send_text_message"
    if not _text_messages_enabled():
        logger.warning(
            "Text messaging is disabled",
            event="texting.send_text_message.disabled",
            data={
                "flag": TEXT_MESSAGES_ENABLED_ENV,
                "error_type": "FEATURE_DISABLED",
            },
        )
        raise ToolError(
            f"Text messaging is disabled by {TEXT_MESSAGES_ENABLED_ENV}",
            tool_name=tool_name,
            is_retryable=False,
            error_type="FEATURE_DISABLED",
        )
    tenant_id, user_id = get_tenant_context()
    if not tenant_id or not user_id:
        raise ToolError(
            "Text messaging requires tenant and user execution context",
            tool_name=tool_name,
            is_retryable=False,
            error_type="GRAPHQL_AUTH_ERROR",
        )

    try:
        recipient = normalize_phone_number(to, tool_name=tool_name)
        text = require_non_empty_str_tool(body, field_name="body", tool_name=tool_name).strip()
        if len(text) > MAX_TEXT_BODY_CHARS:
            raise ToolError(
                f"body cannot exceed {MAX_TEXT_BODY_CHARS} characters",
                tool_name=tool_name,
                is_retryable=False,
                error_type="VALIDATION_ERROR",
            )
    except ToolError as exc:
        logger.warning(
            "Text message tool validation failed",
            event="texting.send_text_message.validation_failed",
            data={**_validation_log_data(to, body), "error_type": exc.error_type},
        )
        raise

    log_data = _recipient_log_data(recipient)

    try:
        response = await execute_graphql(
            "SendTextMessage",
            SEND_TEXT_MESSAGE_MUTATION,
            {"input": {"to": recipient, "body": text}},
            tool_name=tool_name,
            prefer_internal_auth=True,
        )
        payload = extract_graphql_payload(response, "sendTextMessage", tool_name=tool_name)
        if not isinstance(payload, dict):
            raise _unexpected_text_message_payload_error(payload, tool_name=tool_name)
        if not payload.get("success"):
            error = redact_text(str(payload.get("error") or "Unknown error"), max_chars=500)
            raise ToolError(
                f"Failed to send text message: {error}",
                tool_name=tool_name,
                is_retryable=False,
                error_type="TEXT_MESSAGE_PROVIDER_ERROR",
            )
        sid = payload.get("sid")
        if not isinstance(sid, str) or not sid.strip():
            raise ToolError(
                "Text message send response did not include a message sid",
                tool_name=tool_name,
                is_retryable=False,
                error_type="TEXT_MESSAGE_RESPONSE_ERROR",
            )
        sid = sid.strip()
    except ToolError as exc:
        error_message = redact_text(exc.message, max_chars=500)
        logger.warning(
            "Text message send failed",
            event="texting.send_text_message.failed",
            data={**log_data, "error_type": exc.error_type, "error_message": error_message},
        )
        raise
    except Exception as exc:
        error_type = exc.__class__.__name__
        error_message = redact_text(str(exc), max_chars=500)
        logger.warning(
            "Text message send failed",
            event="texting.send_text_message.failed",
            data={
                **log_data,
                "error_type": error_type,
                "error_message": error_message,
            },
        )
        raise ToolError(
            "Failed to send text message",
            tool_name=tool_name,
            details={
                "upstream_error_type": error_type,
                "upstream_error_message": error_message,
            },
            error_type="TEXT_MESSAGE_SEND_ERROR",
        ) from exc

    sent_to = payload.get("to") if isinstance(payload.get("to"), str) else recipient
    masked_recipient = mask_phone_number(sent_to)
    logger.info(
        "Text message sent",
        event="texting.send_text_message.sent",
        data={
            **log_data,
            "to": masked_recipient,
            "sid": sid,
            "status": payload.get("status"),
        },
    )
    return {
        "success": True,
        "sid": sid,
        "status": payload.get("status"),
        "to": masked_recipient,
        "action_handle": {
            "kind": "text_message",
            "origin": "agent",
            "provider": "twilio",
            "sid": sid,
            "to": masked_recipient,
        },
    }
