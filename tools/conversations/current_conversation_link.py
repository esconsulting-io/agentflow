"""
Build authenticated deep links to the current AgentFlow conversation.
"""

from __future__ import annotations

import html
import os
import re
from typing import Annotated, TypedDict
from urllib.parse import quote, urlsplit

from pydantic import Field

from framework import ToolRuntimeContext
from framework.context.tool_context import get_user_id
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.services.access_control_service import verify_conversation_access
from framework.services.conversation_service import ConversationService

_TOOL_NAME = "get_current_conversation_link"
_WEB_BASE_URL_ENV = "AGENTFLOW_WEB_BASE_URL"
_CONVERSATION_ROUTE_PREFIX = "/agent/c"
_CONVERSATION_ID_PATTERN = re.compile(r"^[A-Za-z0-9_.:-]+$")
_MAX_CONVERSATION_ID_CHARS = 256
_MAX_LABEL_CHARS = 120

LinkLabel = Annotated[
    str,
    Field(
        min_length=1,
        max_length=_MAX_LABEL_CHARS,
        description="Concise user-facing link text chosen for the destination.",
    ),
]


class ConversationLinkFormats(TypedDict):
    plain_text: str
    markdown: str
    slack_mrkdwn: str
    html: str


class ConversationLinkResult(TypedDict):
    conversation_id: str
    url: str
    formats: ConversationLinkFormats


def _configured_web_base_url() -> str:
    raw_base_url = os.getenv(_WEB_BASE_URL_ENV)
    if raw_base_url is None:
        raise ToolError(
            f"{_WEB_BASE_URL_ENV} is required to generate conversation links",
            tool_name=_TOOL_NAME,
        )
    elif raw_base_url == "":
        raise ToolError(
            f"{_WEB_BASE_URL_ENV} must not be empty",
            tool_name=_TOOL_NAME,
        )

    if raw_base_url != raw_base_url.strip():
        raise ToolError(
            f"{_WEB_BASE_URL_ENV} must not contain surrounding whitespace",
            tool_name=_TOOL_NAME,
        )

    try:
        parsed = urlsplit(raw_base_url)
    except ValueError as exc:
        raise ToolError(
            f"{_WEB_BASE_URL_ENV} must be a valid URL origin",
            tool_name=_TOOL_NAME,
        ) from exc

    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ToolError(
            f"{_WEB_BASE_URL_ENV} must be an absolute http(s) URL",
            tool_name=_TOOL_NAME,
        )
    try:
        hostname = parsed.hostname
        _port = parsed.port
    except ValueError as exc:
        raise ToolError(
            f"{_WEB_BASE_URL_ENV} must be a valid URL origin",
            tool_name=_TOOL_NAME,
        ) from exc
    if not hostname:
        raise ToolError(
            f"{_WEB_BASE_URL_ENV} must be an absolute http(s) URL",
            tool_name=_TOOL_NAME,
        )
    if parsed.username is not None or parsed.password is not None:
        raise ToolError(
            f"{_WEB_BASE_URL_ENV} cannot include userinfo",
            tool_name=_TOOL_NAME,
        )
    if parsed.path not in {"", "/"}:
        raise ToolError(
            f"{_WEB_BASE_URL_ENV} must be an origin without a path",
            tool_name=_TOOL_NAME,
        )
    if parsed.path == "/":
        raise ToolError(
            f"{_WEB_BASE_URL_ENV} must not have a trailing slash",
            tool_name=_TOOL_NAME,
        )
    if parsed.query or parsed.fragment:
        raise ToolError(
            f"{_WEB_BASE_URL_ENV} cannot include a query string or fragment",
            tool_name=_TOOL_NAME,
        )

    return raw_base_url


def _validate_conversation_id(value: object) -> str:
    if not isinstance(value, str) or not _CONVERSATION_ID_PATTERN.fullmatch(value):
        raise ToolError(
            "get_current_conversation_link requires conversation context",
            tool_name=_TOOL_NAME,
        )
    if len(value) > _MAX_CONVERSATION_ID_CHARS:
        raise ToolError(
            f"conversation_id cannot exceed {_MAX_CONVERSATION_ID_CHARS} characters",
            tool_name=_TOOL_NAME,
        )
    return value


def _validate_label(label: object) -> str:
    if not isinstance(label, str) or not label:
        raise ToolError("label must be a non-empty string", tool_name=_TOOL_NAME)
    if label != label.strip():
        raise ToolError("label must not contain surrounding whitespace", tool_name=_TOOL_NAME)
    if "\n" in label or "\r" in label:
        raise ToolError("label must be a single line", tool_name=_TOOL_NAME)
    if len(label) > _MAX_LABEL_CHARS:
        raise ToolError(f"label cannot exceed {_MAX_LABEL_CHARS} characters", tool_name=_TOOL_NAME)
    return label


def _markdown_link_label(value: str) -> str:
    return value.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")


def _slack_link_label(value: str) -> str:
    return html.escape(value, quote=False).replace("|", "/")


def _build_conversation_url(base_url: str, conversation_id: str) -> str:
    encoded_conversation_id = quote(conversation_id, safe="")
    return f"{base_url}{_CONVERSATION_ROUTE_PREFIX}/{encoded_conversation_id}"


@tool(
    agent=[],
    label="Get Current Conversation Link",
    description=(
        "Generate an authenticated app deep link for the current AgentFlow conversation. "
        "Use this before sharing the current conversation through Slack, email, messages, or chat. Choose a "
        "concise label for the destination before calling. "
        "The result includes plain URL, plain-text, Markdown, Slack mrkdwn, and HTML formats so the "
        "same link can be cleanly reused across mediums: use slack_mrkdwn for Slack, html or plain_text for "
        "email, markdown for chat/docs, and url where formatting is unsupported. Links are not public "
        "share tokens; recipients must sign in and be authorized to access the conversation."
    ),
    tags=["conversations", "links", "sharing"],
    group="Agent Capabilities",
    icon="chat_bubble_left_right",
)
async def get_current_conversation_link(
    label: LinkLabel,
    *,
    runtime: ToolRuntimeContext,
) -> ConversationLinkResult:
    """
    Generate an authenticated deep link for the current conversation.

    Args:
        label: Human-friendly link text to use in formatted outputs.

    Returns:
        A dictionary containing the URL and medium-specific link formats.
    """
    conversation_id = _validate_conversation_id(runtime.conversation.conversation_id)
    link_label = _validate_label(label)

    user_id = get_user_id()
    if not user_id:
        raise ToolError(
            "get_current_conversation_link requires user_id context",
            tool_name=_TOOL_NAME,
        )

    has_access = await verify_conversation_access(conversation_id, user_id, required_access_level="viewer")
    if not has_access:
        raise ToolError("Conversation not found", tool_name=_TOOL_NAME)

    conversation = await ConversationService.get_conversation(conversation_id)
    if conversation is None or not conversation.is_active:
        raise ToolError("Conversation not found", tool_name=_TOOL_NAME)

    base_url = _configured_web_base_url()
    url = _build_conversation_url(base_url, conversation_id)
    markdown_label = _markdown_link_label(link_label)
    slack_label = _slack_link_label(link_label)
    escaped_html_label = html.escape(link_label, quote=False)
    escaped_html_url = html.escape(url, quote=True)

    return {
        "conversation_id": conversation_id,
        "url": url,
        "formats": {
            "plain_text": f"{link_label}: {url}",
            "markdown": f"[{markdown_label}]({url})",
            "slack_mrkdwn": f"<{url}|{slack_label}>",
            "html": f'<a href="{escaped_html_url}">{escaped_html_label}</a>',
        },
    }
