"""Search original persisted turns in the active conversation."""

from __future__ import annotations

from typing import Annotated

from pydantic import Field
from sqlalchemy.exc import SQLAlchemyError

from framework import ToolRuntimeContext
from framework.decorators.tool import tool
from framework.exceptions import ToolError
from framework.memory.conversation_records import (
    MAX_CURRENT_RECALL_CHARS,
    log_recall_failure,
    render_current_conversation_recall,
)
from framework.services.access_control_service import verify_conversation_access
from framework.services.conversation_service import ConversationService

_MAX_QUERY_CHARS = 500
_MAX_MATCHES = 5
_EMPTY_CONTEXT = (
    "No matching records in the current conversation. Earlier conversations are not searched here; "
    "use search_past_conversations for them."
)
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


CurrentConversationSearchQuery = Annotated[
    str,
    Field(
        min_length=1,
        max_length=_MAX_QUERY_CHARS,
        pattern=r"\S",
        description=(
            "2-4 distinctive words expected in the original turn (names, numbers, IDs). Any word can match; "
            "records with all words rank first. 1-500 characters. Example: 'Kestrel spare parts'."
        ),
    ),
]


@tool(
    label="Search Current Conversation",
    description=(
        "Keyword-search the persisted record of THIS conversation, including turns that context compaction "
        "summarized out of your window (a sub-agent searches only its own delegated thread). Matching is Postgres "
        "full-text on word stems: any term can match and records containing all terms rank first, so pass 2-4 "
        "distinctive words (names, numbers, IDs), not a sentence. Returns up to 5 matches under a "
        '`[Conversation] id="..."` header; each match line is tagged `| match` and shows the record, or an excerpt '
        "around the hit for a long record, followed by up to 2 neighbouring records on each side in seq order. "
        "Returns 'No matching records in the current conversation.' when nothing matches. To read a match in full "
        "or see more around it, call read_conversation with the header id and from_seq. For earlier conversations "
        "use search_past_conversations; for stored facts about the user use recall_memory."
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
        try:
            has_access = await verify_conversation_access(conversation_id, user_id, required_access_level="viewer")
        except SQLAlchemyError as e:
            raise _recall_failed(e) from e
        if not has_access:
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
