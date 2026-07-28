"""Search original persisted turns in the active conversation."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field

from framework import ToolRuntimeContext
from framework.context.tool_context import get_user_id
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.services.conversation_service import ConversationService
from tools.conversations._render import MAX_CONTEXT_CHARS, render_current_conversation_recall

_MAX_QUERY_CHARS = 500
_MAX_MATCHES = 5
_EMPTY_CONTEXT = "No relevant context found in the current conversation."

CurrentConversationSearchQuery = Annotated[str, Field(min_length=1, max_length=_MAX_QUERY_CHARS)]


@tool(
    label="Search Current Conversation",
    description=(
        "Keyword-search the full persisted current conversation, including original turns that context "
        "compaction has replaced with a summary in the active model window. Returns the matching turn and "
        "nearby user, assistant, and tool activity. Use concrete terms expected in the original messages."
    ),
    tags=["memory", "search", "conversations"],
    group="Agent Capabilities",
    icon="magnifying_glass",
    evictable=True,
)
async def search_current_conversation(
    query: CurrentConversationSearchQuery,
    *,
    runtime: ToolRuntimeContext,
) -> str:
    if not isinstance(query, str) or not query.strip():
        raise ToolError(
            "query is required",
            tool_name="search_current_conversation",
            details={"query": query},
        )
    if len(query) > _MAX_QUERY_CHARS:
        raise ToolError(
            f"query cannot exceed {_MAX_QUERY_CHARS} characters",
            tool_name="search_current_conversation",
            details={"query_length": len(query)},
        )

    user_id = get_user_id()
    if not user_id:
        raise ToolError(
            "search_current_conversation requires user_id context",
            tool_name="search_current_conversation",
        )
    conversation_id = runtime.conversation.conversation_id
    if not isinstance(conversation_id, str) or not conversation_id:
        raise ToolError(
            "search_current_conversation requires conversation context",
            tool_name="search_current_conversation",
        )

    execution = runtime.execution
    parent_call_id = (
        execution.parent_call_id
        if execution.parent_call_id is not None
        and execution.root_call_id is not None
        and execution.parent_call_id != execution.root_call_id
        else None
    )
    matches = await ConversationService.search_conversations_for_recall(
        query,
        user_id=user_id,
        agent_id=None,
        limit=_MAX_MATCHES,
        conversation_id=conversation_id,
        parent_call_id=parent_call_id,
    )
    if not matches:
        return _EMPTY_CONTEXT

    body = await render_current_conversation_recall(
        matches,
        max_total_chars=MAX_CONTEXT_CHARS,
        parent_call_id=parent_call_id,
    )
    if not body:
        raise ToolError(
            "Relevant current-conversation context was found but could not be reconstructed.",
            tool_name="search_current_conversation",
            is_retryable=True,
            error_type="CONVERSATION_RECALL_FAILED",
        )
    return body
