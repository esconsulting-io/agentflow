"""
Search past conversations and return one reconstructed context block.
"""

from __future__ import annotations

from framework.context.tool_context import get_agent_id, get_user_id
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.services.conversation_service import DAY_AT_A_GLANCE_SOURCE, ConversationService
from tools.conversations._render import (
    MAX_CONTEXT_CHARS,
    render_conversation_recall,
    stringify,
)

logger = get_logger()

_SEARCH_LIMIT = 6
_MAX_MATCHES = 3
_EMPTY_CONTEXT = "No relevant prior conversation context found."


@tool(
    agent=[],
    label="Search Past Conversations",
    description=(
        "Search this agent's past conversations with the current user and return "
        "one reconstructed context block with user messages, assistant responses, "
        "and tool usage. Each message line is prefixed with [seq:N | Role] so you "
        "can pass `from_seq=N` to `read_conversation` to drill in further."
    ),
    tags=["memory", "search", "conversations"],
    group="Agent Capabilities",
    icon="magnifying_glass",
)
async def search_past_conversations(query: str) -> str:
    """
    Search conversation history and return one context string for prompt injection.

    Args:
        query: Search text describing prior topics or decisions to recall.

    Returns:
        Reconstructed conversation context string, or the empty-context
        sentinel when nothing matches.
    """
    normalized_query = " ".join(stringify(query).split())
    if not normalized_query:
        raise ToolError(
            "query is required",
            tool_name="search_past_conversations",
            details={"query": query},
        )

    user_id = get_user_id()
    if not user_id:
        raise ToolError(
            "search_past_conversations requires user_id context",
            tool_name="search_past_conversations",
        )

    agent_id = get_agent_id()
    if not agent_id:
        raise ToolError(
            "search_past_conversations requires agent_id context",
            tool_name="search_past_conversations",
        )

    matches = await ConversationService.search_conversations_for_recall(
        normalized_query,
        user_id=user_id,
        agent_id=agent_id,
        limit=_SEARCH_LIMIT,
        exclude_source=DAY_AT_A_GLANCE_SOURCE,
    )
    if not matches:
        return _EMPTY_CONTEXT

    body = await render_conversation_recall(
        matches,
        max_total_chars=MAX_CONTEXT_CHARS,
        max_matches=_MAX_MATCHES,
    )
    return body or _EMPTY_CONTEXT
