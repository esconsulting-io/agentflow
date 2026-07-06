"""
Search past conversations and return one reconstructed context block.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from framework.context.tool_context import get_agent_id, get_user_id
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.logging.enhanced_logger import get_logger
from framework.services.conversation_service import SYSTEM_CHAT_ORIGIN_TYPE, ConversationService
from tools.conversations._render import (
    MAX_CONTEXT_CHARS,
    render_conversation_recall,
)

logger = get_logger()

_SEARCH_LIMIT = 6
_MAX_MATCHES = 3
_MAX_QUERY_CHARS = 500
_EMPTY_CONTEXT = "No relevant prior conversation context found."

ConversationSearchQuery = Annotated[str, Field(min_length=1, max_length=_MAX_QUERY_CHARS)]


@tool(
    agent=[],
    label="Search Past Conversations",
    description=(
        "Search this agent's past conversations with the current user and return "
        "one reconstructed context block with user messages, assistant responses, "
        "and tool usage. Matching is keyword-based via Postgres full-text search "
        "(not semantic), so pass the concrete terms you expect to appear in those "
        "past turns. An empty/whitespace query is rejected with a ToolError — call "
        "`recall_memory` with an empty query if you want all stored archival memory. "
        "Each message line is prefixed with [seq:N | Role] so you can pass the "
        "[next_seq: N] marker from `read_conversation` to drill in further."
    ),
    tags=["memory", "search", "conversations"],
    group="Agent Capabilities",
    icon="magnifying_glass",
    evictable=True,
)
async def search_past_conversations(query: ConversationSearchQuery) -> str:
    """
    Search conversation history and return one context string for prompt injection.

    Args:
        query: Keyword search text describing prior topics or decisions to recall.
            Must be non-empty after whitespace stripping — an empty query raises
            a ToolError. Matching uses Postgres FTS, not semantic similarity.

    Returns:
        Reconstructed conversation context string, or the empty-context
        sentinel when nothing matches.
    """
    if not isinstance(query, str) or not query.strip():
        raise ToolError(
            "query is required",
            tool_name="search_past_conversations",
            details={"query": query},
        )
    if len(query) > _MAX_QUERY_CHARS:
        raise ToolError(
            f"query cannot exceed {_MAX_QUERY_CHARS} characters",
            tool_name="search_past_conversations",
            details={"query_length": len(query)},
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
        query,
        user_id=user_id,
        agent_id=agent_id,
        limit=_SEARCH_LIMIT,
        exclude_origin_type=SYSTEM_CHAT_ORIGIN_TYPE,
    )
    if not matches:
        return _EMPTY_CONTEXT

    body = await render_conversation_recall(
        matches,
        max_total_chars=MAX_CONTEXT_CHARS,
        max_matches=_MAX_MATCHES,
    )
    return body or _EMPTY_CONTEXT
