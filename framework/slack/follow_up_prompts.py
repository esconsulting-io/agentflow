from __future__ import annotations

from collections.abc import Sequence
import json
import re
from typing import Any, Literal, TypedDict

from framework.citations.egress import expand_visible_citation_parts
from framework.database.base import AGENT_TEXT_PART_TYPE
from framework.llm.helper_models import AgentFlowLLMHelper
from framework.llm.model_registry import background_reasoning_for_model
from framework.logging.enhanced_logger import get_logger
from framework.observability.usage_context import LLMUsageContext
from framework.services import ServiceRegistry
from framework.services.conversation_service import ConversationService
from framework.services.tenant_llm_service import get_tenant_llm_service
from framework.slack.events import SlackTurn

logger = get_logger()

_FOLLOW_UP_CONTEXT_MESSAGE_LIMIT = 5
_FOLLOW_UP_MAX_TOKENS = 300
_FOLLOW_UP_TEMPERATURE = 0.3
_FOLLOW_UP_TITLE_MAX_LENGTH = 75
_BOLD_MARKDOWN_RE = re.compile(r"\*\*([^*]+)\*\*")
_WHITESPACE_RE = re.compile(r"\s+")
_ALLOWED_FOLLOW_UP_SOURCES = frozenset(
    {
        "email",
        "calendar",
        "tasks",
        "crm",
        "knowledge_base",
        "web_search",
        "slack",
        "reminders",
        "meeting_notes",
        "follow_up",
    }
)

FOLLOW_UP_PROMPT = """You will receive the last few messages from a conversation between a user and an AI assistant
as part of a Customer Success focused chat platform. Your job is to suggest 0-3 things the user might want to ask
next based on the conversation history.

HOW YOUR OUTPUT IS USED:
Your suggestions are displayed as clickable buttons the user can select. When selected, the suggestion text is sent
verbatim as the user's next message in the conversation. The user does not edit it first. This means every suggestion
must be phrased exactly as the user would naturally type it to the AI assistant - a question, a request, or an
instruction directed at the assistant.

WHETHER TO SUGGEST (should_suggest):
- true: the conversation has a clear, useful next step the user might want to take.
- false: the conversation is finished, fully answered, or no meaningful follow-up exists. When in doubt, return false.

WRITING RULES:
- Write from the user's perspective, directed at the assistant.
- Be specific to the conversation - reference real names, topics, and details from the messages.
- Keep each suggestion <= 60 characters.
- Bold 1-2 key action words using **...** markdown.
- Never write generic filler ("Tell me more", "Search for more information").
- Never write from the assistant's perspective.

SOURCE MAPPING:
Each suggestion needs a "sources" array indicating which capability it would use.
- Allowed values: email, calendar, tasks, crm, knowledge_base, web_search, slack, reminders, meeting_notes, follow_up
- Use follow_up for conversational questions or clarifications that don't require a specific tool.
- Use a capability source only when the suggestion explicitly requires that system.
- Default to follow_up when uncertain.

GOOD (user-voiced, specific, actionable):
- "**draft** a reply to Sarah?" -> ["email"]
- "**create** a task for the Friday review" -> ["tasks"]
- "**update** this opp to Negotiation?" -> ["crm"]
- "How does this affect our **Q2 targets**?" -> ["follow_up"]

Return ONLY valid JSON:
{
  "should_suggest": true | false,
  "suggestions": [
    {
      "text": "user-voiced suggestion (<= 60 chars) with **bold** action",
      "sources": ["source1"] or ["source1", "source2"]
    }
  ]
}

Rules:
- 0-3 suggestions (0 if should_suggest is false)
- sources must be lowercase, 1-2 per suggestion
- sources must be from the allowed values listed above"""


class LLMConversationMessage(TypedDict):
    role: Literal["user", "assistant"]
    content: str


class FollowUpSuggestion(TypedDict):
    text: str
    sources: list[str]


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
    *,
    tenant_id: str,
    agent_id: str,
    conversation_id: str,
    messages: Sequence[LLMConversationMessage],
) -> list[dict[str, str]]:
    sanitized_messages = [
        {"role": message["role"], "content": message["content"].strip()}
        for message in messages[-_FOLLOW_UP_CONTEXT_MESSAGE_LIMIT:]
        if message.get("content", "").strip()
    ]
    if not sanitized_messages:
        return []

    resolved = await get_tenant_llm_service().resolve_helper_model(
        tenant_id,
        AgentFlowLLMHelper.FOLLOW_UP_SUGGESTIONS,
    )
    if resolved is None:
        return []

    try:
        llm_service = ServiceRegistry.get("llm_service")
        response = await llm_service.create_chat_completion(
            messages=[
                {"role": "system", "content": FOLLOW_UP_PROMPT},
                {"role": "user", "content": json.dumps(sanitized_messages)},
            ],
            model=resolved.model,
            temperature=_FOLLOW_UP_TEMPERATURE,
            stream=False,
            # Pin background reasoning explicitly: this helper must never inherit a
            # chat-path reasoning default, whose change would silently move its
            # cost and latency budget.
            reasoning=background_reasoning_for_model(resolved.model),
            response_format={"type": "json_object"},
            max_tokens=_FOLLOW_UP_MAX_TOKENS,
            tenant_id=tenant_id,
            context=LLMUsageContext(agent_id=agent_id, conversation_id=conversation_id),
            _resolved_model=resolved,
        )
        raw_content = _extract_chat_completion_content(response)
        suggestions = parse_follow_up_suggestions(raw_content)
    except Exception as exc:  # noqa: BLE001 - Slack follow-up prompts are best-effort affordances.
        logger.warning(
            "Slack follow-up prompt generation skipped",
            event="slack_follow_up_prompt_generation_skipped",
            data={"conversation_id": conversation_id, "agent_id": agent_id, "reason": str(exc)},
        )
        return []
    return [follow_up_suggestion_to_slack_prompt(suggestion) for suggestion in suggestions]


def parse_follow_up_suggestions(raw_content: str) -> list[FollowUpSuggestion]:
    parsed = json.loads(raw_content)
    if not isinstance(parsed, dict):
        raise ValueError("Invalid follow-up suggestions response: expected an object")
    if parsed.get("should_suggest") is False:
        return []

    suggestions = parsed.get("suggestions")
    if not isinstance(suggestions, list) or len(suggestions) > 3:
        raise ValueError("Invalid follow-up suggestions response: expected 0-3 suggestions")
    if not suggestions:
        return []

    result: list[FollowUpSuggestion] = []
    for suggestion in suggestions:
        if not isinstance(suggestion, dict):
            raise ValueError("Invalid follow-up suggestions response: each suggestion must be an object")
        text = suggestion.get("text")
        sources = suggestion.get("sources")
        if not isinstance(text, str) or not text.strip() or not isinstance(sources, list):
            raise ValueError("Invalid follow-up suggestions response: each suggestion must have text and sources")
        clean_sources: list[str] = []
        for source in sources:
            if not isinstance(source, str):
                raise ValueError("Invalid follow-up suggestions response: source must be a string")
            if source not in _ALLOWED_FOLLOW_UP_SOURCES:
                raise ValueError(f"Invalid follow-up suggestions response: unknown source '{source}'")
            clean_sources.append(source)
        if len(clean_sources) < 1 or len(clean_sources) > 2:
            raise ValueError("Invalid follow-up suggestions response: sources must contain 1-2 items")
        result.append({"text": text, "sources": clean_sources})
    return result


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


def _extract_chat_completion_content(response: Any) -> str:
    choices = getattr(response, "choices", None)
    if not choices:
        raise ValueError("Invalid follow-up suggestions response: missing choices")
    message = getattr(choices[0], "message", None)
    content = getattr(message, "content", None)
    if not isinstance(content, str):
        raise ValueError("Invalid follow-up suggestions response: missing content")
    return content


def _prompt_title(text: str) -> str:
    title = _BOLD_MARKDOWN_RE.sub(r"\1", text)
    title = _WHITESPACE_RE.sub(" ", title).strip()
    if len(title) <= _FOLLOW_UP_TITLE_MAX_LENGTH:
        return title
    return title[: _FOLLOW_UP_TITLE_MAX_LENGTH - 3].rstrip() + "..."
