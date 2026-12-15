"""Follow-up suggestions shared by conversation surfaces."""

from __future__ import annotations

from collections.abc import Sequence
import json
from typing import Any, Literal

from typing_extensions import TypedDict

from framework.context.usage import LLMUsageContext
from framework.identity.principal import AuthenticatedPrincipal
from framework.llm.helper_models import AgentFlowLLMHelper
from framework.llm.reasoning import background_reasoning_for_model
from framework.observability.enhanced_logger import get_logger
from framework.observability.usage_context import SYSTEM_USAGE_AGENT_NAME
from framework.security.redaction import redact_text
from framework.tenant_models.tenant_llm_service import get_tenant_llm_service
from framework.utils.service_registry import ServiceRegistry

logger = get_logger()

_FOLLOW_UP_CONTEXT_MESSAGE_LIMIT = 5


_FOLLOW_UP_MAX_TOKENS = 300


_FOLLOW_UP_TEMPERATURE = 0.3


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
Your job is to suggest 0-3 things the user might want to ask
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


async def generate_follow_up_suggestions(
    *,
    tenant_id: str,
    agent_id: str | None,
    conversation_id: str | None = None,
    principal: AuthenticatedPrincipal | None = None,
    messages: Sequence[LLMConversationMessage],
) -> list[FollowUpSuggestion]:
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
        principal=principal,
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
            context=LLMUsageContext(
                agent_id=agent_id,
                agent_name=None if agent_id else SYSTEM_USAGE_AGENT_NAME,
                conversation_id=conversation_id,
                budget_context=principal.runtime_budget_context if principal is not None else None,
            ),
            _resolved_model=resolved,
        )
        raw_content = _extract_chat_completion_content(response)
        suggestions = parse_follow_up_suggestions(raw_content)
    except Exception as exc:  # noqa: BLE001 - Follow-up suggestions are best-effort affordances.
        logger.warning(
            "Follow-up suggestion generation skipped",
            event="follow_up_suggestion_generation_skipped",
            data={"conversation_id": conversation_id, "agent_id": agent_id, "reason": redact_text(str(exc))},
            exc_info=True,
        )
        return []
    return suggestions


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


def _extract_chat_completion_content(response: Any) -> str:
    choices = getattr(response, "choices", None)
    if not choices:
        raise ValueError("Invalid follow-up suggestions response: missing choices")
    message = getattr(choices[0], "message", None)
    content = getattr(message, "content", None)
    if not isinstance(content, str):
        raise ValueError("Invalid follow-up suggestions response: missing content")
    return content
