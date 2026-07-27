"""
Slack Tools

GraphQL-based tools for interacting with Slack via the Syncly API.
These tools interact with the Slack endpoints defined in the API's GraphQL schema.
"""

import time
from typing import Annotated, Any, Literal

from pydantic import Field, StrictBool

from config.settings import AGENTFLOW_SHARED_INTEGRATION_ACTIONS_ENABLED
from framework.attachments import resolve_file_attachments
from framework.base_client import depends_on_client
from framework.context.tool_context import get_bearer_token, get_tenant_id, get_user_id
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.integrations.shared_actions import execute_shared_integration_action
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_text
from framework.services.slack_integration_service import SLACK_APP_INTEGRATION_ID
from framework.utils.graphql_helper import execute_graphql
from tools.slack._queries import (
    POST_NOTE_TO_SLACK_MUTATION,
    SEND_SLACK_MESSAGE_MUTATION,
    SLACK_ADD_REACTION_MUTATION,
    SLACK_CHANNEL_HISTORY_QUERY,
    SLACK_CHANNELS_QUERY,
    SLACK_SEARCH_MESSAGES_QUERY,
    SLACK_THREAD_REPLIES_QUERY,
    SLACK_UPLOAD_FILE_MUTATION,
    SLACK_USERS_QUERY,
)
from tools.slack._validators import (
    MAX_SLACK_CHANNEL_CHARS,
    MAX_SLACK_CHANNEL_LIMIT,
    MAX_SLACK_CURSOR_CHARS,
    MAX_SLACK_FILE_ID_CHARS,
    MAX_SLACK_FILE_IDS,
    MAX_SLACK_HISTORY_LIMIT,
    MAX_SLACK_MESSAGE_CHARS,
    MAX_SLACK_NOTE_UUID_CHARS,
    MAX_SLACK_QUERY_CHARS,
    MAX_SLACK_REACTION_CHARS,
    MAX_SLACK_RESULT_TEXT_CHARS,  # noqa: F401 — re-exported for tests
    MAX_SLACK_SCHEDULED_AT_CHARS,
    MAX_SLACK_SEARCH_LIMIT,
    MAX_SLACK_TS_CHARS,
    MAX_SLACK_USER_LIMIT,
    SLACK_TS_PATTERN,
    compact_slack_messages,
    optional_structured_text,
    optional_text,
    prune_empty,
    require_response_list,
    require_response_object,
    require_structured_text,
    require_text,
    truncate_text,
    validate_conversation_type,
    validate_file_ids,
    validate_int_range,
    validate_optional_slack_ts,
    validate_scheduled_at,
    validate_slack_ts,
)

SlackConversationId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=MAX_SLACK_CHANNEL_CHARS,
        pattern=r"^[CDG]",
        description=(
            "Slack conversation ID starting with C (public), D (DM), or G (group/private). "
            "Use list_slack_channels to look up the id. For 1:1 DMs by user-id, use send_slack_dm."
        ),
    ),
]
SlackUserId = Annotated[
    str,
    Field(
        min_length=1,
        max_length=MAX_SLACK_CHANNEL_CHARS,
        pattern=r"^[UW]",
        description=("Slack user ID starting with U or W. Use find_slack_users to look up the id."),
    ),
]
SlackQuery = Annotated[str, Field(min_length=1, max_length=MAX_SLACK_QUERY_CHARS)]
SlackMessageText = Annotated[str, Field(min_length=1, max_length=MAX_SLACK_MESSAGE_CHARS)]
SlackTimestamp = Annotated[str, Field(min_length=1, max_length=MAX_SLACK_TS_CHARS, pattern=SLACK_TS_PATTERN)]
SlackCursor = Annotated[str, Field(min_length=1, max_length=MAX_SLACK_CURSOR_CHARS)]
SlackNoteUuid = Annotated[str, Field(min_length=1, max_length=MAX_SLACK_NOTE_UUID_CHARS)]
SlackReactionName = Annotated[str, Field(min_length=1, max_length=MAX_SLACK_REACTION_CHARS)]
SlackFileId = Annotated[str, Field(min_length=1, max_length=MAX_SLACK_FILE_ID_CHARS)]
SlackScheduledAt = Annotated[str, Field(min_length=1, max_length=MAX_SLACK_SCHEDULED_AT_CHARS)]
SlackChannelLimit = Annotated[int, Field(ge=1, le=MAX_SLACK_CHANNEL_LIMIT)]
SlackUserLimit = Annotated[int, Field(ge=1, le=MAX_SLACK_USER_LIMIT)]
SlackHistoryLimit = Annotated[int, Field(ge=1, le=MAX_SLACK_HISTORY_LIMIT)]
SlackSearchLimit = Annotated[int, Field(ge=1, le=MAX_SLACK_SEARCH_LIMIT)]
SlackFileIdList = Annotated[list[SlackFileId], Field(min_length=1, max_length=MAX_SLACK_FILE_IDS)]

logger = get_logger()

_SLACK_OPERATION_ACTIONS: dict[str, tuple[str, str]] = {
    "SlackConversations": ("channels_read", "slack.conversations.list"),
    "SlackUsers": ("users_read", "slack.users.list"),
    "SlackChannelHistory": ("message_history", "slack.messages.history"),
    "SlackThreadReplies": ("message_history", "slack.threads.replies"),
    "PostNoteToSlack": ("message_send", "syncly.slack.notes.post"),
    "SendSlackMessage": ("message_send", "slack.messages.send"),
    "SlackUploadFile": ("files_write", "slack.files.upload"),
    "SlackAddReaction": ("reactions_write", "slack.reactions.add"),
    "SlackSearchMessages": ("message_search", "slack.messages.search"),
}


def _slack_dependency(capability: str) -> tuple[dict[str, str], ...]:
    return ({"provider_id": SLACK_APP_INTEGRATION_ID, "capability": capability},)


def _slack_api_error(value: Any) -> str:
    return redact_text(str(value or "Unknown error"), max_chars=500)


def _require_slack_auth_context(*, tool_name: str) -> None:
    if get_bearer_token():
        return
    if get_tenant_id() and get_user_id():
        return
    raise ToolError("Slack tools require user authentication context", tool_name=tool_name)


async def _execute_slack_graphql(
    operation_name: str,
    query: str,
    variables: dict[str, Any] | None,
    *,
    tool_name: str,
) -> dict[str, Any]:
    _require_slack_auth_context(tool_name=tool_name)

    if not AGENTFLOW_SHARED_INTEGRATION_ACTIONS_ENABLED:
        return await execute_graphql(operation_name, query, variables, tool_name=tool_name)

    capability, action = _slack_operation_action(operation_name, tool_name=tool_name)
    payload = _slack_action_payload(operation_name, variables, tool_name=tool_name)
    return await execute_shared_integration_action(
        provider_id="slack",
        capability=capability,
        action=action,
        payload=payload,
        tool_name=tool_name,
        graphql_execute=execute_graphql,
        fallback_execute=lambda: execute_graphql(operation_name, query, variables, tool_name=tool_name),
    )


def _slack_operation_action(operation_name: str, *, tool_name: str) -> tuple[str, str]:
    action = _SLACK_OPERATION_ACTIONS.get(operation_name)
    if action is None:
        raise ToolError(f"Unsupported Slack operation for shared action routing: {operation_name}", tool_name=tool_name)
    return action


def _slack_action_payload(
    operation_name: str,
    variables: dict[str, Any] | None,
    *,
    tool_name: str,
) -> dict[str, Any]:
    if variables is None:
        return {}
    if not isinstance(variables, dict):
        raise ToolError("Slack GraphQL variables must be an object", tool_name=tool_name)
    if operation_name in {
        "PostNoteToSlack",
        "SendSlackMessage",
        "SlackUploadFile",
        "SlackAddReaction",
    }:
        input_payload = variables.get("input")
        if not isinstance(input_payload, dict):
            raise ToolError("Slack mutation variables.input must be an object", tool_name=tool_name)
        return input_payload
    return variables


# ---------- Tools ----------


@depends_on_client("graphql")
@tool(
    name="list_slack_channels",
    label="List Slack Channels",
    description=(
        "List Slack destinations with compact output. Returns channels and group DMs by default. "
        "Set include_direct_messages=true to also include 1:1 DMs. "
        "For person-name requests, use find_slack_users + send_slack_message (with user id)."
    ),
    tags=["slack", "channels", "list", "graphql"],
    group="Slack",
    icon="slack",
    timeline_source="slack",
    integration_dependencies=_slack_dependency("channels_read"),
)
async def list_slack_channels(
    include_direct_messages: bool = False,
    include_group_direct_messages: bool = True,
    query: SlackQuery | None = None,
    limit: SlackChannelLimit = 50,
) -> list[dict[str, Any]]:
    """
    List Slack destinations the user is a member of.

    Args:
        include_direct_messages: Include 1:1 DMs in results.
        include_group_direct_messages: Include group DMs in results.
        query: Filter channels by name.
        limit: Max channels to return. Must be a positive integer, max 200.
    """
    tool_name = "list_slack_channels"
    limit = validate_int_range(
        limit,
        field_name="limit",
        minimum=1,
        maximum=MAX_SLACK_CHANNEL_LIMIT,
        tool_name=tool_name,
    )
    query_filter = optional_text(
        query,
        field_name="query",
        tool_name=tool_name,
        max_chars=MAX_SLACK_QUERY_CHARS,
    )
    variables = {
        # Group DMs are part of Slack direct-message conversation families.
        "includeDirectMessages": include_direct_messages or include_group_direct_messages
    }

    data = await _execute_slack_graphql(
        "SlackConversations",
        SLACK_CHANNELS_QUERY,
        variables,
        tool_name=tool_name,
    )
    channels = require_response_list(
        data.get("slackConversations"), field_name="slackConversations", tool_name=tool_name
    )

    query_filter_lower = query_filter.lower() if query_filter else ""

    compact_channels: list[dict[str, Any]] = []
    for raw_channel in channels:
        if not isinstance(raw_channel, dict):
            raise ToolError("slackConversations[] response is malformed", tool_name=tool_name)

        channel_id = require_structured_text(
            raw_channel.get("id"), field_name="slackConversations.id", tool_name=tool_name
        )
        channel_name = require_text(raw_channel.get("name"), field_name="slackConversations.name", tool_name=tool_name)
        conversation_type = validate_conversation_type(raw_channel.get("conversation_type"), tool_name=tool_name)
        if conversation_type == "group_direct_message" and not include_group_direct_messages:
            continue
        if conversation_type == "direct_message" and not include_direct_messages:
            continue

        compact_channel = {
            "id": channel_id,
            "name": channel_name,
            "conversation_type": conversation_type,
            "dm_user_id": raw_channel.get("dm_user_id"),
            "is_private": bool(raw_channel.get("is_private", False)),
            "is_member": bool(raw_channel.get("is_member", True)),
        }

        if query_filter_lower:
            searchable_values = [
                compact_channel["id"],
                compact_channel["name"],
                compact_channel["conversation_type"],
                str(compact_channel.get("dm_user_id") or ""),
            ]
            if not any(query_filter_lower in str(value).lower() for value in searchable_values):
                continue

        compact_channels.append(compact_channel)

    type_order = {
        "public_channel": 0,
        "private_channel": 1,
        "direct_message": 2,
        "group_direct_message": 3,
    }
    compact_channels.sort(
        key=lambda channel: (
            type_order.get(str(channel.get("conversation_type", "")), 99),
            str(channel.get("name", "")).lower(),
        )
    )

    return compact_channels[:limit]


@depends_on_client("graphql")
@tool(
    name="find_slack_users",
    label="Find Slack Users",
    description=(
        "Find Slack users by display name, real name, username, or email and return exact user IDs. "
        "Use this before sending a DM when the user provides a person's name."
    ),
    tags=["slack", "users", "lookup", "graphql"],
    group="Slack",
    icon="slack",
    timeline_source="slack",
    integration_dependencies=_slack_dependency("users_read"),
)
async def find_slack_users(
    query: SlackQuery,
    limit: SlackUserLimit = 10,
) -> list[dict[str, Any]]:
    """
    Find Slack users for identity disambiguation before direct messages.

    Args:
        query: Display name, real name, username, or email to search for.
        limit: Max users to return. Must be a positive integer, max 50.
    """
    tool_name = "find_slack_users"
    query = require_text(query, field_name="query", tool_name=tool_name, max_chars=MAX_SLACK_QUERY_CHARS)
    if query != query.strip():
        raise ToolError(
            "query must have no leading/trailing whitespace",
            tool_name=tool_name,
        )
    limit = validate_int_range(
        limit,
        field_name="limit",
        minimum=1,
        maximum=MAX_SLACK_USER_LIMIT,
        tool_name=tool_name,
    )

    variables: dict[str, Any] = {
        "query": query,
        "limit": limit,
    }
    data = await _execute_slack_graphql(
        "SlackUsers",
        SLACK_USERS_QUERY,
        variables,
        tool_name=tool_name,
    )
    users = require_response_list(data.get("slackUsers"), field_name="slackUsers", tool_name=tool_name)

    compact_users: list[dict[str, Any]] = []
    for user in users:
        if not isinstance(user, dict):
            raise ToolError("slackUsers[] response is malformed", tool_name=tool_name)
        user_id = require_structured_text(user.get("id"), field_name="slackUsers.id", tool_name=tool_name)
        compact_users.append(
            {
                "id": user_id,
                "display_name": user.get("display_name"),
                "real_name": user.get("real_name"),
                "name": user.get("name"),
                "email": user.get("email"),
                "is_bot": bool(user.get("is_bot")),
                "is_deleted": bool(user.get("is_deleted")),
            }
        )
    return compact_users


@depends_on_client("graphql")
@tool(
    name="get_slack_channel_history",
    cache="threshold",
    label="Get Slack Channel History",
    description=(
        "Get recent message history for a Slack conversation. "
        "To fetch one exact message, set oldest and latest to its timestamp, inclusive=true, and limit=1. "
        "Returns {conversation_id, messages: [{ts, user, text, ...}], has_more, next_cursor}."
    ),
    tags=["slack", "history", "messages", "graphql"],
    group="Slack",
    icon="slack",
    timeline_source="slack",
    evictable=True,
    integration_dependencies=_slack_dependency("message_history"),
)
async def get_slack_channel_history(
    channel_id: SlackConversationId,
    limit: SlackHistoryLimit = 50,
    cursor: SlackCursor | None = None,
    oldest: SlackTimestamp | None = None,
    latest: SlackTimestamp | None = None,
    inclusive: StrictBool = False,
) -> dict[str, Any]:
    """
    Get recent message history for a Slack channel or conversation.

    Args:
        channel_id: Slack conversation ID (C.../D.../G...). Use list_slack_channels
            to look up the id from a channel name, or find_slack_users + send_slack_dm
            for 1:1 DMs.
        limit: Max messages to return. Must be a positive integer.
        cursor: Pagination cursor from a previous response's next_cursor.
        oldest: Only return messages after this Slack ts (epoch format, e.g. "1234567890.123456").
        latest: Only return messages before this Slack ts (epoch format, e.g. "1234567890.123456").
        inclusive: Include messages exactly at the oldest/latest boundary. Use true with identical boundaries to fetch
            one exact message by timestamp.
    """
    tool_name = "get_slack_channel_history"
    limit = validate_int_range(
        limit,
        field_name="limit",
        minimum=1,
        maximum=MAX_SLACK_HISTORY_LIMIT,
        tool_name=tool_name,
    )
    cursor = optional_structured_text(
        cursor, field_name="cursor", tool_name=tool_name, max_chars=MAX_SLACK_CURSOR_CHARS
    )
    oldest = validate_optional_slack_ts(oldest, field_name="oldest", tool_name=tool_name)
    latest = validate_optional_slack_ts(latest, field_name="latest", tool_name=tool_name)

    variables: dict[str, Any] = {
        "channel": channel_id,
        "limit": limit,
    }
    if cursor:
        variables["cursor"] = cursor
    if oldest:
        variables["oldest"] = oldest
    if latest:
        variables["latest"] = latest
    if inclusive:
        variables["inclusive"] = True
    data = await _execute_slack_graphql(
        "SlackChannelHistory",
        SLACK_CHANNEL_HISTORY_QUERY,
        variables,
        tool_name=tool_name,
    )
    history = require_response_object(
        data.get("slackChannelHistory"), field_name="slackChannelHistory", tool_name=tool_name
    )
    messages = require_response_list(
        history.get("messages"), field_name="slackChannelHistory.messages", tool_name=tool_name
    )
    response_conversation_id = require_structured_text(
        history.get("conversation_id"), field_name="slackChannelHistory.conversation_id", tool_name=tool_name
    )
    return {
        "conversation_id": response_conversation_id,
        "thread_ts": history.get("thread_ts"),
        "messages": compact_slack_messages(messages, field_name="slackChannelHistory.messages", tool_name=tool_name),
        "has_more": bool(history.get("has_more", False)),
        "next_cursor": history.get("next_cursor"),
    }


@depends_on_client("graphql")
@tool(
    name="get_slack_thread_replies",
    cache="threshold",
    label="Get Slack Thread Replies",
    description=(
        "Get replies for a Slack thread in a conversation. "
        "Returns {conversation_id, thread_ts, messages: [{ts, user, text, ...}], has_more, next_cursor}."
    ),
    tags=["slack", "thread", "history", "messages", "graphql"],
    group="Slack",
    icon="slack",
    timeline_source="slack",
    evictable=True,
    integration_dependencies=_slack_dependency("message_history"),
)
async def get_slack_thread_replies(
    channel_id: SlackConversationId,
    thread_ts: SlackTimestamp,
    limit: SlackHistoryLimit = 50,
    cursor: SlackCursor | None = None,
    oldest: SlackTimestamp | None = None,
    latest: SlackTimestamp | None = None,
) -> dict[str, Any]:
    """
    Get replies for a Slack thread.

    Args:
        channel_id: Slack conversation ID (C.../D.../G...) containing the thread.
            Use list_slack_channels to look up the id.
        thread_ts: Thread timestamp (ts field) of the parent message from channel history.
        limit: Max replies to return. Must be a positive integer.
        cursor: Pagination cursor from a previous response's next_cursor.
        oldest: Only return replies after this Slack ts (epoch format, e.g. "1234567890.123456").
        latest: Only return replies before this Slack ts (epoch format, e.g. "1234567890.123456").
    """
    tool_name = "get_slack_thread_replies"
    thread_ts = validate_slack_ts(thread_ts, field_name="thread_ts", tool_name=tool_name)
    limit = validate_int_range(
        limit,
        field_name="limit",
        minimum=1,
        maximum=MAX_SLACK_HISTORY_LIMIT,
        tool_name=tool_name,
    )
    cursor = optional_structured_text(
        cursor, field_name="cursor", tool_name=tool_name, max_chars=MAX_SLACK_CURSOR_CHARS
    )
    oldest = validate_optional_slack_ts(oldest, field_name="oldest", tool_name=tool_name)
    latest = validate_optional_slack_ts(latest, field_name="latest", tool_name=tool_name)

    variables: dict[str, Any] = {
        "channel": channel_id,
        "thread_ts": thread_ts,
        "limit": limit,
    }
    if cursor:
        variables["cursor"] = cursor
    if oldest:
        variables["oldest"] = oldest
    if latest:
        variables["latest"] = latest
    data = await _execute_slack_graphql(
        "SlackThreadReplies",
        SLACK_THREAD_REPLIES_QUERY,
        variables,
        tool_name=tool_name,
    )
    replies = require_response_object(
        data.get("slackThreadReplies"), field_name="slackThreadReplies", tool_name=tool_name
    )
    messages = require_response_list(
        replies.get("messages"), field_name="slackThreadReplies.messages", tool_name=tool_name
    )
    response_conversation_id = require_structured_text(
        replies.get("conversation_id"), field_name="slackThreadReplies.conversation_id", tool_name=tool_name
    )
    return {
        "conversation_id": response_conversation_id,
        "thread_ts": replies.get("thread_ts", thread_ts),
        "messages": compact_slack_messages(messages, field_name="slackThreadReplies.messages", tool_name=tool_name),
        "has_more": bool(replies.get("has_more", False)),
        "next_cursor": replies.get("next_cursor"),
    }


@depends_on_client("graphql")
@tool(
    name="post_meeting_notes_to_slack",
    label="Post Meeting Notes",
    description=(
        "Post meeting notes to a Slack channel. Requires a note UUID and a conversation ID. "
        "Returns {success, note_uuid, note, conversation_id}."
    ),
    tags=["slack", "notes", "meeting", "post", "graphql"],
    group="Slack",
    icon="slack",
    timeline_source="slack",
    require_approval=True,
    integration_dependencies=_slack_dependency("message_send"),
)
async def post_meeting_notes_to_slack(
    note_uuid: SlackNoteUuid,
    channel_id: SlackConversationId,
    body: SlackMessageText | None = None,
) -> dict[str, Any]:
    """
    Post meeting notes to a Slack channel.

    Args:
        note_uuid: UUID of the note to post.
        channel_id: Slack conversation ID (C.../D.../G...). Use list_slack_channels
            to look up the id from a channel name.
        body: Custom body text. If omitted, uses note content.
    """
    tool_name = "post_meeting_notes_to_slack"
    note_uuid = require_structured_text(
        note_uuid,
        field_name="note_uuid",
        tool_name=tool_name,
        max_chars=MAX_SLACK_NOTE_UUID_CHARS,
    )
    body = optional_text(body, field_name="body", tool_name=tool_name, max_chars=MAX_SLACK_MESSAGE_CHARS)

    payload = {
        "noteUuid": note_uuid,
        "channel": channel_id,
    }
    if body is not None:
        payload["body"] = body
    variables = {"input": payload}

    started_at_ts = _current_slack_timestamp()
    data = await _execute_slack_graphql(
        "PostNoteToSlack",
        POST_NOTE_TO_SLACK_MUTATION,
        variables,
        tool_name=tool_name,
    )
    result = require_response_object(data.get("postNoteToSlack"), field_name="postNoteToSlack", tool_name=tool_name)
    note = result.get("note")
    note_name = note.get("name") if isinstance(note, dict) else None
    message = await _find_recent_slack_message(
        channel=channel_id,
        text_candidates=[candidate for candidate in (body, note_name) if isinstance(candidate, str) and candidate],
        oldest=started_at_ts,
        tool_name=tool_name,
    )
    ts = message["ts"]
    thread_ts = message.get("thread_ts") or ts
    return _slack_message_result(
        conversation_id=channel_id,
        ts=ts,
        thread_ts=thread_ts,
        text=message.get("text"),
        extra={
            "note_uuid": note_uuid,
            "note": note,
            "permalink": message.get("permalink"),
        },
    )


def _slack_action_handle(
    *,
    conversation_id: str | None,
    ts: str | None,
    thread_ts: str | None,
    scheduled: bool = False,
    scheduled_message_id: str | None = None,
    scheduled_at: str | None = None,
) -> dict[str, Any]:
    return {
        "kind": "slack_message",
        "origin": "agent",
        "provider": "slack",
        "conversation_id": conversation_id,
        "ts": ts,
        "thread_ts": thread_ts,
        "scheduled": scheduled,
        "scheduled_message_id": scheduled_message_id,
        "scheduled_at": scheduled_at,
    }


def _slack_message_result(
    *,
    conversation_id: str | None,
    ts: str | None,
    thread_ts: str | None,
    text: str | None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return prune_empty(
        {
            "success": True,
            "conversation_id": conversation_id,
            "ts": ts,
            "thread_ts": thread_ts,
            "text": text,
            **(extra or {}),
            "action_handle": _slack_action_handle(
                conversation_id=conversation_id,
                ts=ts,
                thread_ts=thread_ts,
            ),
        }
    )


def _current_slack_timestamp() -> str:
    return f"{time.time():.6f}"


def _slack_text_matches_post(message_text: str, text_candidates: list[str]) -> bool:
    return any(
        message_text == candidate or message_text.startswith((f"{candidate}\n", f"{candidate} "))
        for candidate in text_candidates
    )


async def _find_recent_slack_message(
    *,
    channel: str,
    text_candidates: list[str],
    oldest: str | None,
    tool_name: str,
) -> dict[str, Any]:
    try:
        messages = await _recent_slack_messages(
            channel=channel,
            thread_ts=None,
            limit=10,
            oldest=oldest,
            tool_name=tool_name,
        )
    except ToolError as exc:
        logger.warning(
            "Slack post verification failed after send",
            event="slack_post_verification_failed",
            data={"error_type": exc.error_type, "error": exc.message},
            tool=tool_name,
        )
        raise ToolError(
            "Slack post succeeded, but message verification failed; do not retry the post unless the user asks",
            tool_name=tool_name,
            error_type="SlackPostVerificationError",
            is_retryable=False,
            details={"verification_error_type": exc.error_type, "verification_error": exc.message},
        ) from exc

    for message in messages:
        message_text = message.get("text")
        if not isinstance(message_text, str):
            continue
        if _slack_text_matches_post(message_text, text_candidates):
            ts = message.get("ts")
            try:
                validate_slack_ts(ts, field_name="ts", tool_name=tool_name)
                return message
            except ToolError:
                continue
    raise ToolError(
        "Slack post succeeded, but the posted message timestamp could not be verified; "
        "do not retry the post unless the user asks",
        tool_name=tool_name,
        error_type="SlackPostVerificationError",
        is_retryable=False,
        details={"reason": "no_matching_recent_message"},
    )


async def _find_uploaded_slack_message(
    *,
    channel: str,
    file_ids: set[str],
    thread_ts: str | None,
    tool_name: str,
) -> dict[str, Any]:
    try:
        messages = await _recent_slack_messages(
            channel=channel,
            thread_ts=thread_ts,
            limit=20,
            oldest=None,
            tool_name=tool_name,
        )
    except ToolError as exc:
        logger.warning(
            "Slack upload verification failed after send",
            event="slack_upload_verification_failed",
            data={"error_type": exc.error_type, "error": exc.message},
            tool=tool_name,
        )
        raise ToolError(
            "Slack upload succeeded, but message verification failed; do not retry the upload unless the user asks",
            tool_name=tool_name,
            error_type="SlackUploadVerificationError",
            is_retryable=False,
            details={"verification_error_type": exc.error_type, "verification_error": exc.message},
        ) from exc

    for message in messages:
        message_file_ids = {
            file.get("id") for file in message.get("files", []) if isinstance(file, dict) and file.get("id")
        }
        if file_ids & message_file_ids:
            ts = message.get("ts")
            try:
                validate_slack_ts(ts, field_name="ts", tool_name=tool_name)
                return message
            except ToolError:
                continue
    raise ToolError(
        "Slack upload succeeded, but the posted message timestamp could not be verified; "
        "do not retry the upload unless the user asks",
        tool_name=tool_name,
        error_type="SlackUploadVerificationError",
        is_retryable=False,
        details={"reason": "no_matching_recent_file_message"},
    )


async def _recent_slack_messages(
    *,
    channel: str,
    thread_ts: str | None,
    limit: int,
    oldest: str | None,
    tool_name: str,
) -> list[dict[str, Any]]:
    if thread_ts:
        operation_name = "SlackThreadReplies"
        query = SLACK_THREAD_REPLIES_QUERY
        payload_key = "slackThreadReplies"
        variables = {"channel": channel, "thread_ts": thread_ts, "limit": limit}
    else:
        operation_name = "SlackChannelHistory"
        query = SLACK_CHANNEL_HISTORY_QUERY
        payload_key = "slackChannelHistory"
        variables = {"channel": channel, "limit": limit}
    if oldest:
        variables["oldest"] = oldest

    data = await _execute_slack_graphql(operation_name, query, variables, tool_name=tool_name)
    history = require_response_object(data.get(payload_key), field_name=payload_key, tool_name=tool_name)
    return compact_slack_messages(
        require_response_list(history.get("messages"), field_name=f"{payload_key}.messages", tool_name=tool_name),
        field_name=f"{payload_key}.messages",
        tool_name=tool_name,
    )


def _slack_upload_result(
    *,
    conversation_id: str,
    message: dict[str, Any],
    text: str | None,
    files: list[dict[str, Any]],
) -> dict[str, Any]:
    ts = message["ts"]
    return _slack_message_result(
        conversation_id=conversation_id,
        ts=ts,
        thread_ts=message.get("thread_ts") or ts,
        text=text,
        extra={"files": files},
    )


async def _send_slack_message_via_graphql(
    *,
    channel: str,
    text: str,
    thread_ts: str | None,
    scheduled_at: str | None,
    tool_name: str,
) -> dict[str, Any]:
    variables: dict[str, Any] = {
        "input": {
            "channel": channel,
            "text": text,
        }
    }
    if thread_ts:
        variables["input"]["thread_ts"] = thread_ts
    if scheduled_at:
        variables["input"]["scheduledAt"] = scheduled_at

    data = await _execute_slack_graphql(
        "SendSlackMessage",
        SEND_SLACK_MESSAGE_MUTATION,
        variables,
        tool_name=tool_name,
    )
    result = require_response_object(data.get("sendSlackMessage"), field_name="sendSlackMessage", tool_name=tool_name)

    if not result.get("ok"):
        error = _slack_api_error(result.get("error"))
        raise ToolError(
            f"Slack API error: {error}",
            tool_name=tool_name,
        )

    sent_ts = result.get("ts")
    conversation_id = result.get("channel")
    response_thread_ts = result.get("thread_ts") or variables["input"].get("thread_ts") or sent_ts
    scheduled_at_response = result.get("scheduledAt")
    scheduled_message_id = result.get("scheduled_message_id")
    scheduled = bool(result.get("scheduled"))
    return {
        "success": True,
        "ts": sent_ts,
        "conversation_id": conversation_id,
        "user": result.get("user"),
        "text": text,
        "scheduled": scheduled,
        "scheduled_message_id": scheduled_message_id,
        "scheduled_at": scheduled_at_response,
        "thread_ts": response_thread_ts,
        "action_handle": _slack_action_handle(
            conversation_id=conversation_id,
            ts=sent_ts,
            thread_ts=response_thread_ts,
            scheduled=scheduled,
            scheduled_message_id=scheduled_message_id,
            scheduled_at=scheduled_at_response,
        ),
    }


@depends_on_client("graphql")
@tool(
    name="send_slack_message",
    label="Send Slack Message",
    description=(
        "Send a message or upload files in a Slack channel or existing DM. "
        "Provide text for text-only messages. Provide file_ids from prior tool results to upload files; "
        "text is optional when file_ids are provided. text is required unless file_ids are provided. "
        "scheduled_at cannot be combined with file_ids because file uploads send immediately. "
        "For 1:1 DMs by person-name, use find_slack_users + send_slack_dm instead. "
        "Results include conversation_id, ts, thread_ts, text, and action_handle."
    ),
    tags=["slack", "message", "send", "file", "graphql"],
    group="Slack",
    icon="slack",
    timeline_source="slack",
    require_approval=True,
    integration_dependencies=_slack_dependency("message_send"),
)
async def send_slack_message(
    channel_id: SlackConversationId,
    text: SlackMessageText | None = None,
    thread_ts: SlackTimestamp | None = None,
    scheduled_at: SlackScheduledAt | None = None,
    file_ids: SlackFileIdList | None = None,
) -> dict[str, Any]:
    """
    Send a message or upload files in Slack.

    Args:
        channel_id: Slack conversation ID (C.../D.../G...). Use list_slack_channels
            to look up the id from a channel name. For 1:1 DMs to a user id, use
            send_slack_dm instead.
        text: Message content. Supports Slack mrkdwn formatting. Required unless file_ids are provided.
        thread_ts: Thread timestamp to reply to. Use the ts value from a message in channel history.
        scheduled_at: ISO 8601 datetime for future delivery (e.g. "2026-02-13T14:00:00Z").
        file_ids: File IDs (from prior tool results) to upload. scheduled_at cannot be combined with file_ids.
    """
    tool_name = "send_slack_message"
    text_value = optional_text(
        text,
        field_name="text",
        tool_name=tool_name,
        max_chars=MAX_SLACK_MESSAGE_CHARS,
    )
    thread_value = validate_optional_slack_ts(thread_ts, field_name="thread_ts", tool_name=tool_name)
    file_values = validate_file_ids(file_ids, tool_name=tool_name)
    scheduled_at_text = optional_structured_text(
        scheduled_at,
        field_name="scheduled_at",
        tool_name=tool_name,
        max_chars=MAX_SLACK_SCHEDULED_AT_CHARS,
    )

    # --- Message / file mode ---
    has_files = bool(file_values)
    has_text = bool(text_value)

    if not has_text and not has_files:
        raise ToolError("text is required unless file_ids are provided", tool_name=tool_name)

    if has_files and scheduled_at_text is not None:
        raise ToolError(
            "scheduled_at cannot be combined with file_ids: file uploads send immediately. "
            "Omit scheduled_at for uploads, or schedule a text-only message without file_ids.",
            tool_name=tool_name,
        )

    # Upload files first if provided.
    file_results: list[dict[str, Any]] = []
    if has_files:
        file_results = await _upload_slack_files(
            channel=channel_id,
            file_ids=file_values,
            thread_ts=thread_value,
            initial_comment=text_value if has_text else None,
            tool_name=tool_name,
        )
        uploaded_file_ids = {file["file_id"] for file in file_results if file.get("file_id")}
        posted_message = await _find_uploaded_slack_message(
            channel=channel_id,
            file_ids=uploaded_file_ids,
            thread_ts=thread_value,
            tool_name=tool_name,
        )
        return _slack_upload_result(
            conversation_id=channel_id,
            message=posted_message,
            text=text_value if has_text else posted_message.get("text"),
            files=file_results,
        )

    # Standard message send (no files).
    scheduled_at_value = (
        validate_scheduled_at(scheduled_at_text, tool_name=tool_name) if scheduled_at_text is not None else None
    )
    return await _send_slack_message_via_graphql(
        channel=channel_id,
        text=text_value,
        thread_ts=thread_value,
        scheduled_at=scheduled_at_value,
        tool_name=tool_name,
    )


@depends_on_client("graphql")
@tool(
    name="add_slack_reaction",
    label="Add Slack Reaction",
    description=(
        "Add an emoji reaction to an existing Slack message. "
        "Provide channel_id, message_ts, and emoji without surrounding colons. "
        "Use Slack message history tools to find message_ts when needed."
    ),
    tags=["slack", "reaction", "graphql"],
    group="Slack",
    icon="slack",
    timeline_source="slack",
    integration_dependencies=_slack_dependency("reactions_write"),
)
async def add_slack_reaction(
    channel_id: SlackConversationId,
    message_ts: SlackTimestamp,
    emoji: SlackReactionName,
) -> dict[str, Any]:
    """
    Add an emoji reaction to a Slack message.

    Args:
        channel_id: Slack conversation ID (C.../D.../G...) containing the message.
        message_ts: Timestamp of the message to react to.
        emoji: Emoji name without colons (e.g. "thumbsup").
    """
    tool_name = "add_slack_reaction"
    message_ts_value = validate_slack_ts(message_ts, field_name="message_ts", tool_name=tool_name)
    emoji_value = require_structured_text(
        emoji,
        field_name="emoji",
        tool_name=tool_name,
        max_chars=MAX_SLACK_REACTION_CHARS,
    )
    if ":" in emoji_value:
        raise ToolError("emoji must be an emoji name without colons", tool_name=tool_name)
    if any(char.isspace() for char in emoji_value):
        raise ToolError("emoji cannot contain whitespace", tool_name=tool_name)

    return await _add_slack_reaction(
        channel=channel_id,
        emoji=emoji_value,
        message_ts=message_ts_value,
        tool_name=tool_name,
    )


@depends_on_client("graphql")
@tool(
    name="send_slack_dm",
    label="Send Slack Direct Message",
    description=(
        "Send a 1:1 direct message to a Slack user by user ID. "
        "Use find_slack_users first to resolve a person's name to their user id. "
        "For posting to channels or replying in threads, use send_slack_message with a channel_id."
    ),
    tags=["slack", "message", "send", "dm", "graphql"],
    group="Slack",
    icon="slack",
    timeline_source="slack",
    require_approval=True,
    integration_dependencies=_slack_dependency("message_send"),
)
async def send_slack_dm(
    user_id: SlackUserId,
    text: SlackMessageText,
    scheduled_at: SlackScheduledAt | None = None,
) -> dict[str, Any]:
    """
    Send a 1:1 direct message to a Slack user.

    Args:
        user_id: Slack user ID (U.../W...). Use find_slack_users to look up the id.
        text: Message content. Supports Slack mrkdwn formatting.
        scheduled_at: ISO 8601 datetime for future delivery (e.g. "2026-02-13T14:00:00Z").
    """
    tool_name = "send_slack_dm"
    text_value = require_text(
        text,
        field_name="text",
        tool_name=tool_name,
        max_chars=MAX_SLACK_MESSAGE_CHARS,
    )
    scheduled_at_text = optional_structured_text(
        scheduled_at,
        field_name="scheduled_at",
        tool_name=tool_name,
        max_chars=MAX_SLACK_SCHEDULED_AT_CHARS,
    )
    scheduled_at_value = (
        validate_scheduled_at(scheduled_at_text, tool_name=tool_name) if scheduled_at_text is not None else None
    )
    # Slack's chat.postMessage accepts a user id (U.../W...) as the channel; the
    # server opens or reuses the 1:1 DM transparently. We pipe through the same
    # mutation as send_slack_message but with the user id in place of a
    # conversation id.
    return await _send_slack_message_via_graphql(
        channel=user_id,
        text=text_value,
        thread_ts=None,
        scheduled_at=scheduled_at_value,
        tool_name=tool_name,
    )


async def _add_slack_reaction(
    *,
    channel: str,
    emoji: str,
    message_ts: str,
    tool_name: str,
) -> dict[str, Any]:
    """Add a reaction emoji to a Slack message."""
    variables = {
        "input": {
            "channel": channel,
            "name": emoji,
            "timestamp": message_ts,
        }
    }
    data = await _execute_slack_graphql(
        "SlackAddReaction",
        SLACK_ADD_REACTION_MUTATION,
        variables,
        tool_name=tool_name,
    )
    result = require_response_object(data.get("slackAddReaction"), field_name="slackAddReaction", tool_name=tool_name)
    if not result.get("ok"):
        error = _slack_api_error(result.get("error"))
        raise ToolError(f"Slack API error: {error}", tool_name=tool_name)

    return {
        "success": True,
        "conversation_id": channel,
        "reaction": emoji,
        "message_ts": message_ts,
    }


async def _upload_slack_files(
    *,
    channel: str,
    file_ids: list[str],
    thread_ts: str | None,
    initial_comment: str | None,
    tool_name: str,
) -> list[dict[str, Any]]:
    """Resolve file IDs and upload them to a Slack channel."""
    attachments = await resolve_file_attachments(file_ids, tool_name=tool_name)
    if not attachments:
        raise ToolError("No valid files to upload", tool_name=tool_name)

    results: list[dict[str, Any]] = []
    for i, attachment in enumerate(attachments):
        variables: dict[str, Any] = {
            "input": {
                "channel": channel,
                "filename": attachment["name"],
                "contentBase64": attachment["contentBase64"],
                "contentType": attachment["contentType"],
            }
        }
        if thread_ts:
            variables["input"]["threadTs"] = thread_ts
        # Attach the comment to the first file only.
        if initial_comment and i == 0:
            variables["input"]["initialComment"] = initial_comment

        data = await _execute_slack_graphql(
            "SlackUploadFile",
            SLACK_UPLOAD_FILE_MUTATION,
            variables,
            tool_name=tool_name,
        )
        result = require_response_object(data.get("slackUploadFile"), field_name="slackUploadFile", tool_name=tool_name)
        if not result.get("ok"):
            error = _slack_api_error(result.get("error"))
            raise ToolError(
                f"Slack file upload error after {len(results)} successful upload(s): {error}",
                tool_name=tool_name,
                details={"uploaded_files": results},
                is_retryable=False,
            )

        file_info = result.get("file", {})
        file_id = file_info.get("id") if isinstance(file_info, dict) else None
        if not isinstance(file_id, str) or not file_id:
            raise ToolError("Slack upload succeeded but did not return a file id", tool_name=tool_name)
        results.append(
            prune_empty(
                {
                    "file_id": file_id,
                    "name": file_info.get("name", attachment["name"]),
                    "permalink": file_info.get("permalink"),
                }
            )
        )

    return results


@depends_on_client("graphql")
@tool(
    name="search_slack_messages",
    label="Search Slack Messages",
    description=(
        "Search across all Slack channels for messages matching a query. "
        "Returns matching messages with channel info and permalinks. "
        "Use this for cross-channel keyword searches (e.g. 'what did the customer say about pricing'). "
        "For browsing a specific channel's recent history, use get_slack_channel_history instead."
    ),
    tags=["slack", "search", "messages", "graphql"],
    group="Slack",
    icon="slack",
    timeline_source="slack",
    evictable=True,
    integration_dependencies=_slack_dependency("message_search"),
)
async def search_slack_messages(
    query: SlackQuery,
    count: SlackSearchLimit = 20,
    cursor: SlackCursor | None = None,
    sort: Literal["timestamp", "score"] = "timestamp",
    sort_dir: Literal["desc", "asc"] = "desc",
) -> dict[str, Any]:
    """
    Search Slack messages across all channels the user has access to.

    Args:
        query: Search query. Supports Slack search modifiers (e.g. "from:@user", "in:#channel", "before:2026-01-01").
        count: Max results to return. Must be a positive integer, max 100.
        cursor: Pagination cursor from a previous response's next_cursor.
        sort: Sort field — "timestamp" (default) or "score" (relevance).
        sort_dir: Sort direction — "desc" (newest first, default) or "asc".
    """
    tool_name = "search_slack_messages"
    query = require_text(query, field_name="query", tool_name=tool_name, max_chars=MAX_SLACK_QUERY_CHARS)
    count = validate_int_range(
        count,
        field_name="count",
        minimum=1,
        maximum=MAX_SLACK_SEARCH_LIMIT,
        tool_name=tool_name,
    )
    cursor = optional_structured_text(
        cursor, field_name="cursor", tool_name=tool_name, max_chars=MAX_SLACK_CURSOR_CHARS
    )
    if sort not in ("timestamp", "score"):
        raise ToolError("sort must be one of: timestamp, score", tool_name=tool_name)
    if sort_dir not in ("asc", "desc"):
        raise ToolError("sort_dir must be one of: asc, desc", tool_name=tool_name)

    variables: dict[str, Any] = {
        "query": query,
        "count": count,
        "sort": sort,
        "sortDir": sort_dir,
    }
    if cursor:
        variables["cursor"] = cursor

    data = await _execute_slack_graphql(
        "SlackSearchMessages",
        SLACK_SEARCH_MESSAGES_QUERY,
        variables,
        tool_name=tool_name,
    )
    result = require_response_object(
        data.get("slackSearchMessages"), field_name="slackSearchMessages", tool_name=tool_name
    )
    messages = require_response_list(
        result.get("messages"), field_name="slackSearchMessages.messages", tool_name=tool_name
    )

    compact_messages = []
    for msg in messages:
        if not isinstance(msg, dict):
            raise ToolError("slackSearchMessages.messages[] response is malformed", tool_name=tool_name)
        compact_messages.append(
            {
                "ts": msg.get("ts"),
                "text": truncate_text(msg.get("text")),
                "user": msg.get("user"),
                "channel_id": msg.get("channelId"),
                "channel_name": msg.get("channelName"),
                "permalink": msg.get("permalink"),
            }
        )

    return {
        "total": result.get("total", 0),
        "messages": compact_messages,
        "next_cursor": result.get("next_cursor"),
    }
