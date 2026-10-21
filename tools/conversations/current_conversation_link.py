"""Build deep links to the current AgentFlow conversation."""

from __future__ import annotations

import html
import os
import re
from typing import Annotated, Literal, TypedDict
from urllib.parse import quote, urlsplit

from pydantic import Field

from framework import ToolRuntimeContext
from framework.context.tool_context import get_tenant_id, get_user_id
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.services.access_control_service import verify_conversation_access
from framework.services.conversation_service import ConversationService

_TOOL_NAME = "get_current_conversation_link"
_WEB_BASE_URL_ENV = "AGENTFLOW_WEB_BASE_URL"
_REQUIRED_ACCESS_LEVEL: Literal["viewer"] = "viewer"

LinkLabel = Annotated[
    str,
    Field(
        min_length=1,
        max_length=120,
        pattern=r"^\S(?:[^\r\n]*\S)?$",
        description="Concise user-facing link text chosen for the destination.",
    ),
]


class ConversationLinkFormats(TypedDict):
    plain_text: str
    markdown: str
    slack_mrkdwn: str
    html: str


class ConversationLinkAccess(TypedDict):
    requires_authentication: Literal[True]
    required_conversation_access: Literal["viewer"]
    public_share_token: Literal[False]


class ConversationLinkResult(TypedDict):
    conversation_id: str
    url: str
    formats: ConversationLinkFormats
    access: ConversationLinkAccess


def _configured_web_base_url() -> str:
    """Resolve an origin, optionally substituting one hostname label from tenant context."""
    raw_base_url = os.getenv(_WEB_BASE_URL_ENV)
    if raw_base_url is None:
        raise ToolError(
            f"{_WEB_BASE_URL_ENV} is required to generate conversation links",
            tool_name=_TOOL_NAME,
        )
    if raw_base_url != raw_base_url.strip():
        raise ToolError(
            f"{_WEB_BASE_URL_ENV} must not contain surrounding whitespace",
            tool_name=_TOOL_NAME,
        )

    try:
        parsed = urlsplit(raw_base_url)
        hostname = parsed.hostname
        _ = parsed.port
    except ValueError as exc:
        raise ToolError(
            f"{_WEB_BASE_URL_ENV} must be a valid URL origin",
            tool_name=_TOOL_NAME,
        ) from exc
    if (
        parsed.scheme not in {"http", "https"}
        or not hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path
        or parsed.query
        or parsed.fragment
    ):
        raise ToolError(
            f"{_WEB_BASE_URL_ENV} must be an absolute http(s) origin without userinfo, path, query, or fragment",
            tool_name=_TOOL_NAME,
        )

    if "{" in raw_base_url or "}" in raw_base_url:
        if (
            raw_base_url.count("{tenant}") != 1
            or "{tenant}" not in hostname.split(".")
            or "{" in raw_base_url.replace("{tenant}", "")
            or "}" in raw_base_url.replace("{tenant}", "")
        ):
            raise ToolError(
                f"{_WEB_BASE_URL_ENV} allows one {{tenant}} placeholder as a complete hostname label",
                tool_name=_TOOL_NAME,
            )
        tenant = get_tenant_id()
        if not tenant or re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", tenant) is None:
            raise ToolError(
                f"{_WEB_BASE_URL_ENV} requires a tenant context containing one lowercase DNS label",
                tool_name=_TOOL_NAME,
            )
        return raw_base_url.replace("{tenant}", tenant)

    return raw_base_url


@tool(
    label="Get Current Conversation Link",
    description=(
        "Generate an app deep link for the current AgentFlow conversation. "
        "Use this before sharing the current conversation through Slack, email, messages, or chat. Choose a "
        "concise label for the destination before calling. "
        "The result includes plain URL, plain-text, Markdown, Slack mrkdwn, and HTML formats so the "
        "same link can be cleanly reused across mediums: use slack_mrkdwn for Slack, html or plain_text for "
        "email, markdown for chat/docs, and url where formatting is unsupported."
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
    Generate a deep link for the current conversation.

    Args:
        label: Human-friendly link text to use in formatted outputs.

    Returns:
        A dictionary containing the URL and medium-specific link formats.
    """
    conversation_id = runtime.conversation.conversation_id
    if conversation_id is None:
        raise ToolError(
            "get_current_conversation_link requires conversation context",
            tool_name=_TOOL_NAME,
        )

    user_id = get_user_id()
    if not user_id:
        raise ToolError(
            "get_current_conversation_link requires user_id context",
            tool_name=_TOOL_NAME,
        )

    has_access = await verify_conversation_access(
        conversation_id,
        user_id,
        required_access_level=_REQUIRED_ACCESS_LEVEL,
    )
    if not has_access:
        raise ToolError("Conversation not found", tool_name=_TOOL_NAME)

    conversation = await ConversationService.get_conversation(conversation_id)
    if conversation is None or not conversation.is_active:
        raise ToolError("Conversation not found", tool_name=_TOOL_NAME)

    base_url = _configured_web_base_url()
    url = f"{base_url}/agent/c/{quote(conversation_id, safe='')}"
    markdown_label = label.replace("\\", "\\\\").replace("[", "\\[").replace("]", "\\]")
    slack_label = html.escape(label, quote=False).replace("|", "/")
    escaped_html_label = html.escape(label, quote=False)
    escaped_html_url = html.escape(url, quote=True)

    return {
        "conversation_id": conversation_id,
        "url": url,
        "formats": {
            "plain_text": f"{label}: {url}",
            "markdown": f"[{markdown_label}]({url})",
            "slack_mrkdwn": f"<{url}|{slack_label}>",
            "html": f'<a href="{escaped_html_url}">{escaped_html_label}</a>',
        },
        "access": {
            "requires_authentication": True,
            "required_conversation_access": _REQUIRED_ACCESS_LEVEL,
            "public_share_token": False,
        },
    }
