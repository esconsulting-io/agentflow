from __future__ import annotations

from collections.abc import Sequence
import re
from typing import Literal

from framework.citations.egress import expand_visible_citation_parts
from framework.database.base import AGENT_TEXT_PART_TYPE
from framework.logging.enhanced_logger import get_logger
from framework.services.conversation_service import ConversationService
from framework.services.follow_up_suggestions import (
    _FOLLOW_UP_CONTEXT_MESSAGE_LIMIT,
    FollowUpSuggestion,
    LLMConversationMessage,
    generate_follow_up_suggestions,
)
from framework.slack.events import SlackTurn

logger = get_logger()

_FOLLOW_UP_TITLE_MAX_LENGTH = 75
_BOLD_MARKDOWN_RE = re.compile(r"\*\*([^*]+)\*\*")
_WHITESPACE_RE = re.compile(r"\s+")


async def build_slack_follow_up_messages(
    *,
    conversation_id: str,
    turn: SlackTurn,
    assistant_text: str,
) -> list[LLMConversationMessage]:
    """Build the same last-message context shape that the SPA sends to /llm/chat."""
    messages = await _load_recent_conversation_messages(conversation_id)
    user_text = _turn_user_message(turn)
    assistant_text = assistant_text.strip()
    if messages and not _latest_assistant_matches(messages, assistant_text):
        if user_text and not _latest_user_matches(messages, user_text):
            messages.append({"role": "user", "content": user_text})
        if assistant_text:
            messages.append({"role": "assistant", "content": assistant_text})
    elif not messages:
        if user_text:
            messages.append({"role": "user", "content": user_text})
        if assistant_text:
            messages.append({"role": "assistant", "content": assistant_text})
    return messages[-_FOLLOW_UP_CONTEXT_MESSAGE_LIMIT:]


async def generate_slack_follow_up_prompts(
    *, tenant_id: str, agent_id: str, conversation_id: str, messages: Sequence[LLMConversationMessage]
) -> list[dict[str, str]]:
    suggestions = await generate_follow_up_suggestions(
        tenant_id=tenant_id, agent_id=agent_id, conversation_id=conversation_id, messages=messages
    )
    return [follow_up_suggestion_to_slack_prompt(suggestion) for suggestion in suggestions]


def follow_up_suggestion_to_slack_prompt(suggestion: FollowUpSuggestion) -> dict[str, str]:
    text = suggestion["text"].strip()
    return {"title": _prompt_title(text), "message": text}


async def _load_recent_conversation_messages(conversation_id: str) -> list[LLMConversationMessage]:
    try:
        total = await ConversationService.count_visible_root_message_parts(conversation_id)
        if total <= 0:
            return []
        offset = max(total - _FOLLOW_UP_CONTEXT_MESSAGE_LIMIT, 0)
        parts, _ = await ConversationService.list_conversation_message_parts(
            conversation_id,
            limit=_FOLLOW_UP_CONTEXT_MESSAGE_LIMIT,
            offset=offset,
        )
    except Exception as exc:  # noqa: BLE001 - current Slack turn text is a safe fallback.
        logger.warning(
            "Could not load Slack conversation history for follow-up prompts",
            event="slack_follow_up_history_load_failed",
            data={"conversation_id": conversation_id, "reason": str(exc)},
        )
        return []

    parts = await expand_visible_citation_parts(parts, surface="slack_follow_up")
    messages: list[LLMConversationMessage] = []
    for part in parts:
        content = (part.content or "").strip()
        if not content:
            continue
        role: Literal["user", "assistant"] = "assistant" if part.part_type == AGENT_TEXT_PART_TYPE else "user"
        messages.append({"role": role, "content": content})
    return messages


def _turn_user_message(turn: SlackTurn) -> str:
    if turn.text.strip():
        return turn.text.strip()
    if not turn.file_ids:
        return ""
    return (
        "Please review the attached Slack files."
        if len(turn.file_ids) > 1
        else "Please review the attached Slack file."
    )


def _latest_assistant_matches(messages: Sequence[LLMConversationMessage], assistant_text: str) -> bool:
    return bool(
        assistant_text
        and messages
        and messages[-1]["role"] == "assistant"
        and messages[-1]["content"].strip() == assistant_text
    )


def _latest_user_matches(messages: Sequence[LLMConversationMessage], user_text: str) -> bool:
    return bool(
        user_text and messages and messages[-1]["role"] == "user" and messages[-1]["content"].strip() == user_text
    )


def _prompt_title(text: str) -> str:
    title = _BOLD_MARKDOWN_RE.sub(r"\1", text)
    title = _WHITESPACE_RE.sub(" ", title).strip()
    if len(title) <= _FOLLOW_UP_TITLE_MAX_LENGTH:
        return title
    return title[: _FOLLOW_UP_TITLE_MAX_LENGTH - 3].rstrip() + "..."
