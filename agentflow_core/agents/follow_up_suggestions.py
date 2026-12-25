"""Follow-up suggestions shared by conversation surfaces."""

from __future__ import annotations

from collections.abc import Sequence
import json
from typing import Any, Literal

from typing_extensions import TypedDict

from agentflow_core.context.usage import LLMUsageContext
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.helper_models import AgentFlowLLMHelper
from agentflow_core.llm.reasoning import background_reasoning_for_model
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.observability.usage_context import SYSTEM_USAGE_AGENT_NAME
from agentflow_core.security.redaction import redact_text
from agentflow_core.tenant_models.tenant_llm_service import get_tenant_llm_service
from agentflow_core.utils.service_registry import ServiceRegistry

logger = get_logger()

_FOLLOW_UP_CONTEXT_MESSAGE_LIMIT = 5


_FOLLOW_UP_MAX_TOKENS = 300


_FOLLOW_UP_TEMPERATURE = 0.3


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

Suggest only conversational next steps that can be answered from these messages.
Do not assume access to any tools, integrations or external data. Use ["follow_up"] as the only source.
Example: "How does this affect our **Q2 targets**?"

Return only JSON with a boolean should_suggest and an array of suggestions.
{"should_suggest":true,"suggestions":[{"text":"What are the **tradeoffs**?","sources":["follow_up"]}]}"""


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
    if not isinstance(parsed.get("should_suggest"), bool):
        raise ValueError("Invalid follow-up suggestions response: expected boolean should_suggest")
    if not parsed["should_suggest"]:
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
        if sources != ["follow_up"]:
            raise ValueError("Invalid follow-up suggestions response: only conversational follow-ups are available")
        result.append({"text": text, "sources": sources})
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
