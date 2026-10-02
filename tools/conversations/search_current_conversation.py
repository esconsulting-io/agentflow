"""Search original persisted turns in the active conversation."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field
from sqlalchemy.exc import SQLAlchemyError

from framework import ToolRuntimeContext
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.services.access_control_service import verify_conversation_access
from framework.services.conversation_service import ConversationService
from tools.conversations._render import MAX_CURRENT_RECALL_CHARS, log_recall_failure, render_current_conversation_recall

_MAX_QUERY_CHARS = 500
_MAX_MATCHES = 5
_EMPTY_CONTEXT = "No relevant context found in the current conversation."
_TOOL_NAME = "search_current_conversation"


def _recall_failed(cause: BaseException | None) -> ToolError:
    if cause is not None:
        log_recall_failure(
            "search_current_conversation.failed",
            "search_current_conversation could not load matching records",
            error=cause,
            tool_name=_TOOL_NAME,
        )
    return ToolError(
        "Matching records in the current conversation were found but could not be loaded. Retry the search.",
        tool_name=_TOOL_NAME,
        is_retryable=True,
        error_type="CONVERSATION_RECALL_FAILED",
    )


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

    user_id = runtime.identity.user_id
    conversation_id = runtime.conversation.conversation_id
    if not user_id or not conversation_id:
        raise ToolError(
            "search_current_conversation requires user and conversation context.",
            tool_name=_TOOL_NAME,
            is_retryable=False,
            error_type="MISSING_CONTEXT",
        )

    execution = runtime.execution
    parent_call_id = (
        execution.parent_call_id
        if execution.parent_call_id is not None
        and execution.root_call_id is not None
        and execution.parent_call_id != execution.root_call_id
        else None
    )
    try:
        matches = await ConversationService.search_conversations_for_recall(
            query,
            user_id=user_id,
            agent_id=None,
            limit=_MAX_MATCHES,
            conversation_id=conversation_id,
            parent_call_id=parent_call_id,
        )
    except SQLAlchemyError as e:
        raise _recall_failed(e) from e
    if not matches:
        if not await verify_conversation_access(conversation_id, user_id, required_access_level="viewer"):
            raise ToolError(
                "Conversation not found.",
                tool_name=_TOOL_NAME,
                is_retryable=False,
                error_type="CONVERSATION_NOT_FOUND",
            )
        return _EMPTY_CONTEXT

    try:
        body = await render_current_conversation_recall(
            matches,
            max_total_chars=MAX_CURRENT_RECALL_CHARS,
            parent_call_id=parent_call_id,
        )
    except SQLAlchemyError as e:
        raise _recall_failed(e) from e
    if not body:
        raise _recall_failed(None)
    return body
