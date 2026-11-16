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
from framework.models.enums import NON_INTERACTIVE_ORIGIN_TYPE_FILTER
from framework.services.conversation_service import ConversationService
from framework.services.settings_service import SettingsService
from framework.utils.datetime_utils import as_utc_naive
from framework.utils.validation import validate_iso_datetime_tz
from tools.conversations._render import (
    MAX_CONTEXT_CHARS,
    log_recall_failure,
    render_conversation_recall,
)

_SEARCH_LIMIT = 6
_MAX_MATCHES = 3
_MAX_QUERY_CHARS = 500
_EMPTY_CONTEXT = (
    "No matching past conversations. The current conversation is not searched here; "
    "use search_current_conversation for it."
)
_TOOL_NAME = "search_past_conversations"
_MORE_MATCHES_OMITTED = "[more_matches_omitted: narrow the query or add start_datetime/end_datetime]"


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


ConversationSearchQuery = Annotated[
    str,
    Field(
        min_length=1,
        max_length=_MAX_QUERY_CHARS,
        pattern=r"\S",
        description=(
            "Distinctive keywords expected in the past messages. Any word can match; conversations with all words "
            "rank first. 1-500 characters. Example: 'Acme renewal discount'."
        ),
    ),
]
ConversationBound = Annotated[
    str | None,
    Field(
        max_length=40,
        description=(
            "ISO 8601 datetime with UTC offset, e.g. '2026-09-01T00:00:00Z'. Only conversations started at/after "
            "(start) or before (end) this moment are searched."
        ),
    ),
]


@tool(
    label="Search Past Conversations",
    description=(
        "Keyword-search this agent's PAST conversations with the current user; the current conversation is "
        "excluded (use search_current_conversation for it). Matching is Postgres full-text on word stems, not "
        "semantic: any term can match and conversations containing all terms rank first, so pass 2-5 distinctive "
        "terms (names, codenames, numbers), not common words. Returns up to 3 sections, each headed "
        '`[Conversation] id="..." title="..."` with about 5 records either side of the best match as '
        "`[seq:N | Role]` lines (the match line tagged `| match`, showing the record or, for a long record, an "
        "excerpt around the hit), plus `[more_matches_omitted]` when more conversations matched; otherwise "
        "'No matching past conversations.'. For time-scoped requests pass start_datetime/end_datetime as ISO 8601 "
        "with a UTC offset. To read more of a match call read_conversation(target_conversation_id=<id>, "
        "from_seq=<seq>). For durable user facts or preferences use recall_memory."
    ),
    tags=["memory", "search", "conversations"],
    group="Agent Capabilities",
    icon="magnifying_glass",
    evictable=True,
)
async def search_past_conversations(
    query: ConversationSearchQuery,
    start_datetime: ConversationBound = None,
    end_datetime: ConversationBound = None,
    *,
    runtime: ToolRuntimeContext,
) -> str:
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
            validate_iso_datetime_tz(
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
            validate_iso_datetime_tz(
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

    try:
        settings = await SettingsService().get_settings(user_id)
    except SQLAlchemyError as e:
        raise _recall_failed(e) from e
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
            exclude_origin_type=NON_INTERACTIVE_ORIGIN_TYPE_FILTER,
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
        omitted_marker=_MORE_MATCHES_OMITTED,
    )
    if not body:
        raise _recall_failed(None)
    return body
