"""
Search past conversations and return one reconstructed context block.
"""

from __future__ import annotations

from typing import Annotated

from pydantic import Field
from sqlalchemy.exc import SQLAlchemyError

from framework import ToolRuntimeContext
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.services.conversation_service import SYSTEM_CHAT_ORIGIN_TYPE, ConversationService
from framework.services.settings_service import SettingsService
from framework.utils.datetime_utils import as_utc_naive
from framework.utils.validation import require_iso_datetime_tz
from tools.conversations._render import (
    MAX_CONTEXT_CHARS,
    log_recall_failure,
    render_conversation_recall,
)

_SEARCH_LIMIT = 6
_MAX_MATCHES = 3
_MAX_QUERY_CHARS = 500
_EMPTY_CONTEXT = "No relevant prior conversation context found."
_TOOL_NAME = "search_past_conversations"


def _recall_failed(cause: BaseException | None) -> ToolError:
    if cause is not None:
        log_recall_failure(
            "search_past_conversations.failed",
            "search_past_conversations could not load matching conversations",
            error=cause,
            tool_name=_TOOL_NAME,
        )
    return ToolError(
        "Matching past conversations were found but could not be reconstructed. Retry the search.",
        tool_name=_TOOL_NAME,
        is_retryable=True,
        error_type="CONVERSATION_RECALL_FAILED",
    )


ConversationSearchQuery = Annotated[str, Field(min_length=1, max_length=_MAX_QUERY_CHARS)]


@tool(
    label="Search Past Conversations",
    description=(
        "Search this agent's past conversations with the current user and return "
        "one reconstructed context block with user messages, assistant responses, "
        "and tool usage. Matching is keyword-based via Postgres full-text search "
        "(not semantic), so pass the concrete terms you expect to appear in those "
        "past turns. Use start_datetime/end_datetime for time-scoped requests; resolve "
        "relative dates against the current datetime and pass ISO 8601 values with timezone. "
        "An empty/whitespace query is rejected with a ToolError — call "
        "`recall_memory` with an empty query if you want the default view-all memory result. "
        "Each message line is prefixed with [seq:N | Role] so you can pass the "
        "[next_seq: N] marker from `read_conversation` to drill in further."
    ),
    tags=["memory", "search", "conversations"],
    group="Agent Capabilities",
    icon="magnifying_glass",
    evictable=True,
)
async def search_past_conversations(
    query: ConversationSearchQuery,
    start_datetime: str | None = None,
    end_datetime: str | None = None,
    *,
    runtime: ToolRuntimeContext,
) -> str:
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

    user_id = runtime.identity.user_id
    agent_id = runtime.identity.agent_id
    if not user_id or not agent_id:
        raise ToolError(
            "search_past_conversations requires user and agent context.",
            tool_name=_TOOL_NAME,
            is_retryable=False,
            error_type="MISSING_CONTEXT",
        )

    started_after = (
        as_utc_naive(
            require_iso_datetime_tz(
                start_datetime,
                field_name="start_datetime",
                tool_name="search_past_conversations",
            )
        )
        if start_datetime is not None
        else None
    )
    started_before = (
        as_utc_naive(
            require_iso_datetime_tz(
                end_datetime,
                field_name="end_datetime",
                tool_name="search_past_conversations",
            )
        )
        if end_datetime is not None
        else None
    )
    if started_after is not None and started_before is not None and started_before <= started_after:
        raise ToolError(
            "end_datetime must be after start_datetime.",
            tool_name="search_past_conversations",
            is_retryable=False,
            error_type="VALIDATION_ERROR",
        )

    settings = await SettingsService().get_settings(user_id)
    if not settings["capabilities"]["memoryEnabled"]:
        raise ToolError(
            "Memory is turned off in the user's settings, so past conversations can't be searched. "
            "Tell the user they can turn Memory on in Settings.",
            tool_name=_TOOL_NAME,
            is_retryable=False,
            error_type="MEMORY_DISABLED",
        )

    try:
        matches = await ConversationService.search_conversations_for_recall(
            query,
            user_id=user_id,
            agent_id=agent_id,
            limit=_SEARCH_LIMIT,
            exclude_origin_type=SYSTEM_CHAT_ORIGIN_TYPE,
            exclude_conversation_id=runtime.conversation.conversation_id,
            started_after=started_after,
            started_before=started_before,
        )
    except SQLAlchemyError as e:
        raise _recall_failed(e) from e
    if not matches:
        return _EMPTY_CONTEXT

    body = await render_conversation_recall(
        matches,
        max_total_chars=MAX_CONTEXT_CHARS,
        max_matches=_MAX_MATCHES,
    )
    if not body:
        raise _recall_failed(None)
    return body
