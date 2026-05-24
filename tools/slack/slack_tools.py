"""
Slack Tools

GraphQL-based tools for interacting with Slack via the Syncly API.
These tools interact with the Slack endpoints defined in the API's GraphQL schema.
"""

from datetime import datetime, timezone
import logging
import re
from typing import Annotated, Any, Literal

from pydantic import Field

from config.settings import MAIN_AGENT_NAME
from framework.attachments import resolve_file_attachments
from framework.base_client import depends_on_client
from framework.context.tool_context import get_bearer_token, get_tenant_id, get_user_id
from framework.decorators import tool
from framework.exceptions import ToolError
from framework.security.redaction import redact_text
from framework.utils.graphql_helper import execute_graphql

logger = logging.getLogger(__name__)

SlackSendAction = Literal["message", "upload_files", "reaction"]
SLACK_CONVERSATION_TYPES = frozenset({"public_channel", "private_channel", "direct_message", "group_direct_message"})
MAX_SLACK_CHANNEL_LIMIT = 200
MAX_SLACK_USER_LIMIT = 50
MAX_SLACK_HISTORY_LIMIT = 100
MAX_SLACK_SEARCH_LIMIT = 100
MAX_SLACK_FILE_IDS = 10
MAX_SLACK_QUERY_CHARS = 500
MAX_SLACK_CHANNEL_CHARS = 512
MAX_SLACK_MESSAGE_CHARS = 40000
MAX_SLACK_RESULT_TEXT_CHARS = 2000
MAX_SLACK_CURSOR_CHARS = 1024
MAX_SLACK_NOTE_UUID_CHARS = 128
MAX_SLACK_REACTION_CHARS = 100
MAX_SLACK_FILE_ID_CHARS = 256
MAX_SLACK_SCHEDULED_AT_CHARS = 64
MAX_SLACK_TS_CHARS = 32
SLACK_TS_PATTERN = r"^\d+(?:\.\d+)?$"
SLACK_TS_RE = re.compile(SLACK_TS_PATTERN)

SlackChannel = Annotated[str, Field(min_length=1, max_length=MAX_SLACK_CHANNEL_CHARS)]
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


def _safe_error_message(exc: Exception, *, max_chars: int = 500) -> str:
    return redact_text(str(exc), max_chars=max_chars)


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
    return await execute_graphql(operation_name, query, variables, tool_name=tool_name)


def _raise_slack_tool_error(exc: Exception, *, tool_name: str, action: str) -> None:
    if isinstance(exc, ToolError):
        raise exc
    error_msg = _safe_error_message(exc)
    if "not connected" in error_msg.lower() or "not integrated to slack" in error_msg.lower():
        raise ToolError(
            "User does not have Slack integration connected. Please connect Slack in Settings.",
            tool_name=tool_name,
        ) from exc
    logger.error(f"Failed to {action}: {error_msg}")
    raise ToolError(f"Failed to {action}: {error_msg}", tool_name=tool_name) from exc


def _require_text(
    value: Any,
    *,
    field_name: str,
    tool_name: str,
    max_chars: int | None = None,
) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ToolError(f"{field_name} is required", tool_name=tool_name)
    if max_chars is not None and len(value) > max_chars:
        raise ToolError(f"{field_name} cannot exceed {max_chars} characters", tool_name=tool_name)
    return value


def _optional_text(
    value: Any,
    *,
    field_name: str,
    tool_name: str,
    max_chars: int | None = None,
) -> str | None:
    if value is None:
        return None
    return _require_text(value, field_name=field_name, tool_name=tool_name, max_chars=max_chars)


def _require_structured_text(
    value: Any,
    *,
    field_name: str,
    tool_name: str,
    max_chars: int | None = None,
) -> str:
    text = _require_text(value, field_name=field_name, tool_name=tool_name, max_chars=max_chars)
    if text != text.strip():
        raise ToolError(f"{field_name} cannot contain surrounding whitespace", tool_name=tool_name)
    return text


def _optional_structured_text(
    value: Any,
    *,
    field_name: str,
    tool_name: str,
    max_chars: int | None = None,
) -> str | None:
    if value is None:
        return None
    return _require_structured_text(value, field_name=field_name, tool_name=tool_name, max_chars=max_chars)


def _validate_int_range(value: Any, *, field_name: str, minimum: int, maximum: int, tool_name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ToolError(
            f"{field_name} must be an integer between {minimum} and {maximum}",
            tool_name=tool_name,
        )
    if value < minimum or value > maximum:
        raise ToolError(f"{field_name} must be between {minimum} and {maximum}", tool_name=tool_name)
    return value


def _require_response_object(value: Any, *, field_name: str, tool_name: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ToolError(f"{field_name} response is malformed", tool_name=tool_name)
    return value


def _require_response_list(value: Any, *, field_name: str, tool_name: str) -> list[Any]:
    if not isinstance(value, list):
        raise ToolError(f"{field_name} response is malformed", tool_name=tool_name)
    return value


def _validate_channel(value: Any, *, tool_name: str) -> str:
    channel = _require_structured_text(
        value,
        field_name="channel",
        tool_name=tool_name,
        max_chars=MAX_SLACK_CHANNEL_CHARS,
    )
    if channel.startswith("#"):
        raise ToolError("channel must be a channel name without '#' or a Slack conversation ID", tool_name=tool_name)
    return channel


def _validate_slack_ts(value: Any, *, field_name: str, tool_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ToolError(f"{field_name} is required", tool_name=tool_name)
    if value != value.strip():
        raise ToolError(f"{field_name} cannot contain surrounding whitespace", tool_name=tool_name)
    if len(value) > MAX_SLACK_TS_CHARS:
        raise ToolError(f"{field_name} cannot exceed {MAX_SLACK_TS_CHARS} characters", tool_name=tool_name)
    if not SLACK_TS_RE.match(value):
        raise ToolError(f"{field_name} must be a Slack timestamp like 1737678000.123456", tool_name=tool_name)
    return value


def _validate_optional_slack_ts(value: Any, *, field_name: str, tool_name: str) -> str | None:
    if value is None:
        return None
    return _validate_slack_ts(value, field_name=field_name, tool_name=tool_name)


def _validate_file_ids(file_ids: list[str] | None, *, tool_name: str) -> list[str]:
    if file_ids is None:
        return []
    if not isinstance(file_ids, list):
        raise ToolError("file_ids must be a list of file ID strings", tool_name=tool_name)
    if not file_ids:
        raise ToolError("file_ids must include at least one file ID", tool_name=tool_name)
    if len(file_ids) > MAX_SLACK_FILE_IDS:
        raise ToolError(f"file_ids cannot include more than {MAX_SLACK_FILE_IDS} files", tool_name=tool_name)

    validated: list[str] = []
    seen: set[str] = set()
    for file_id in file_ids:
        if not isinstance(file_id, str) or not file_id:
            raise ToolError("file_ids[] is required", tool_name=tool_name)
        if file_id != file_id.strip():
            raise ToolError("file_ids[] cannot contain surrounding whitespace", tool_name=tool_name)
        if len(file_id) > MAX_SLACK_FILE_ID_CHARS:
            raise ToolError(f"file_ids[] cannot exceed {MAX_SLACK_FILE_ID_CHARS} characters", tool_name=tool_name)
        if file_id in seen:
            raise ToolError(f"file_ids contains duplicate file ID `{file_id}`", tool_name=tool_name)
        seen.add(file_id)
        validated.append(file_id)
    return validated


def _truncate_text(value: Any, *, max_chars: int = MAX_SLACK_RESULT_TEXT_CHARS) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if len(text) <= max_chars:
        return text
    return text[:max_chars] + "..."


def _prune_empty(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: cleaned for key, item in value.items() if not _is_empty_value(cleaned := _prune_empty(item))}
    if isinstance(value, list):
        return [cleaned for item in value if not _is_empty_value(cleaned := _prune_empty(item))]
    return value


def _is_empty_value(value: Any) -> bool:
    return value is None or value == "" or (isinstance(value, (list, dict)) and len(value) == 0)


def _compact_slack_file(file: Any) -> dict[str, Any] | None:
    if not isinstance(file, dict):
        return None
    return _prune_empty(
        {
            "id": file.get("id"),
            "name": file.get("name") or file.get("title"),
            "mimetype": file.get("mimetype"),
            "filetype": file.get("filetype"),
            "size": file.get("size"),
            "permalink": file.get("permalink"),
        }
    )


def _compact_slack_attachment(attachment: Any) -> dict[str, Any] | None:
    if not isinstance(attachment, dict):
        return None
    return _prune_empty(
        {
            "title": attachment.get("title"),
            "text": _truncate_text(attachment.get("text")),
            "author_name": attachment.get("author_name"),
        }
    )


def _compact_slack_reaction(reaction: Any) -> dict[str, Any] | None:
    if not isinstance(reaction, dict):
        return None
    return _prune_empty({"name": reaction.get("name"), "count": reaction.get("count")})


def _compact_slack_message(message: dict[str, Any]) -> dict[str, Any]:
    files = [_compact_slack_file(file) for file in (message.get("files") or []) if isinstance(file, dict)]
    attachments = [
        _compact_slack_attachment(attachment)
        for attachment in (message.get("attachments") or [])
        if isinstance(attachment, dict)
    ]
    reactions = [
        _compact_slack_reaction(reaction) for reaction in (message.get("reactions") or []) if isinstance(reaction, dict)
    ]
    return _prune_empty(
        {
            "ts": message.get("ts"),
            "thread_ts": message.get("thread_ts"),
            "text": _truncate_text(message.get("text")),
            "user": message.get("user"),
            "subtype": message.get("subtype"),
            "bot_id": message.get("bot_id"),
            "parent_user_id": message.get("parent_user_id"),
            "reply_count": message.get("reply_count"),
            "latest_reply": message.get("latest_reply"),
            "files": files,
            "attachments": attachments,
            "reactions": reactions,
        }
    )


def _compact_slack_messages(messages: list[Any], *, field_name: str, tool_name: str) -> list[dict[str, Any]]:
    compacted: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            raise ToolError(f"{field_name}[] response is malformed", tool_name=tool_name)
        compacted.append(_compact_slack_message(message))
    return compacted


def _validate_scheduled_at(value: str, *, tool_name: str) -> str:
    if not value:
        raise ToolError(
            "scheduled_at must be a non-empty ISO 8601 datetime",
            tool_name=tool_name,
        )

    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ToolError(
            "scheduled_at must be a valid ISO 8601 datetime",
            tool_name=tool_name,
        ) from exc

    if parsed.tzinfo is None:
        raise ToolError(
            "scheduled_at must include a timezone offset or Z",
            tool_name=tool_name,
        )

    return parsed.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def _validate_conversation_type(value: Any, *, tool_name: str) -> str:
    if not isinstance(value, str) or not value:
        raise ToolError("Slack conversations response is missing conversation_type", tool_name=tool_name)
    if value != value.strip():
        raise ToolError("Slack conversations response has whitespace around conversation_type", tool_name=tool_name)
    if value not in SLACK_CONVERSATION_TYPES:
        raise ToolError(f"Slack conversations response has unsupported conversation_type: {value}", tool_name=tool_name)
    return value


# ---------- GraphQL Documents ----------

SLACK_CHANNELS_QUERY = """
query SlackConversations($includeDirectMessages: Boolean) {
  slackConversations(includeDirectMessages: $includeDirectMessages) {
    id
    name
    is_private
    conversation_type
    dm_user_id
    is_member
  }
}
"""

SLACK_USERS_QUERY = """
query SlackUsers($query: String, $limit: Int) {
  slackUsers(query: $query, limit: $limit) {
    id
    name
    display_name
    real_name
    email
    is_bot
    is_deleted
  }
}
"""

SLACK_CHANNEL_HISTORY_QUERY = """
query SlackChannelHistory(
  $channel: String!
  $limit: Int
  $cursor: String
  $oldest: String
  $latest: String
) {
  slackChannelHistory(
    channel: $channel
    limit: $limit
    cursor: $cursor
    oldest: $oldest
    latest: $latest
  ) {
    conversation_id
    thread_ts
    has_more
    next_cursor
    messages {
      ts
      thread_ts
      text
      user
      subtype
      bot_id
      parent_user_id
      reply_count
      latest_reply
      files
      attachments
      reactions
    }
  }
}
"""

SLACK_THREAD_REPLIES_QUERY = """
query SlackThreadReplies(
  $channel: String!
  $thread_ts: String!
  $limit: Int
  $cursor: String
  $oldest: String
  $latest: String
) {
  slackThreadReplies(
    channel: $channel
    thread_ts: $thread_ts
    limit: $limit
    cursor: $cursor
    oldest: $oldest
    latest: $latest
  ) {
    conversation_id
    thread_ts
    has_more
    next_cursor
    messages {
      ts
      thread_ts
      text
      user
      subtype
      bot_id
      parent_user_id
      reply_count
      latest_reply
      files
      attachments
      reactions
    }
  }
}
"""

POST_NOTE_TO_SLACK_MUTATION = """
mutation PostNoteToSlack($input: PostNoteToSlackInput!) {
  postNoteToSlack(input: $input) {
    note {
      uuid
      name
    }
  }
}
"""

SEND_SLACK_MESSAGE_MUTATION = """
mutation SendSlackMessage($input: SendSlackMessageInput!) {
  sendSlackMessage(input: $input) {
    ok
    ts
    channel
    user
    scheduled
    scheduled_message_id
    scheduledAt
    error
  }
}
"""

SLACK_ADD_REACTION_MUTATION = """
mutation SlackAddReaction($input: SlackAddReactionInput!) {
  slackAddReaction(input: $input) {
    ok
    error
  }
}
"""

SLACK_UPLOAD_FILE_MUTATION = """
mutation SlackUploadFile($input: SlackUploadFileInput!) {
  slackUploadFile(input: $input) {
    ok
    file {
      id
      name
      permalink
    }
    error
  }
}
"""

SLACK_SEARCH_MESSAGES_QUERY = """
query SlackSearchMessages($query: String!, $count: Int, $cursor: String, $sort: String, $sortDir: String) {
  slackSearchMessages(query: $query, count: $count, cursor: $cursor, sort: $sort, sortDir: $sortDir) {
    total
    messages {
      ts
      text
      user
      channelId
      channelName
      permalink
    }
    next_cursor
  }
}
"""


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
    source_type="slack",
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
    limit = _validate_int_range(
        limit,
        field_name="limit",
        minimum=1,
        maximum=MAX_SLACK_CHANNEL_LIMIT,
        tool_name=tool_name,
    )
    query_filter = _optional_text(
        query,
        field_name="query",
        tool_name=tool_name,
        max_chars=MAX_SLACK_QUERY_CHARS,
    )

    variables = {
        # Group DMs are part of Slack direct-message conversation families.
        "includeDirectMessages": include_direct_messages or include_group_direct_messages
    }

    try:
        data = await _execute_slack_graphql(
            "SlackConversations",
            SLACK_CHANNELS_QUERY,
            variables,
            tool_name=tool_name,
        )
        channels = _require_response_list(
            data.get("slackConversations"), field_name="slackConversations", tool_name=tool_name
        )

        query_filter_lower = query_filter.lower() if query_filter else ""

        compact_channels: list[dict[str, Any]] = []
        for raw_channel in channels:
            if not isinstance(raw_channel, dict):
                raise ToolError("slackConversations[] response is malformed", tool_name=tool_name)

            channel_id = _require_structured_text(
                raw_channel.get("id"), field_name="slackConversations.id", tool_name=tool_name
            )
            channel_name = _require_text(
                raw_channel.get("name"), field_name="slackConversations.name", tool_name=tool_name
            )
            conversation_type = _validate_conversation_type(raw_channel.get("conversation_type"), tool_name=tool_name)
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
    except Exception as e:  # noqa: BLE001
        _raise_slack_tool_error(e, tool_name=tool_name, action="list Slack channels")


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
    source_type="slack",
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
    query = _require_text(query, field_name="query", tool_name=tool_name, max_chars=MAX_SLACK_QUERY_CHARS)
    limit = _validate_int_range(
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

    try:
        data = await _execute_slack_graphql(
            "SlackUsers",
            SLACK_USERS_QUERY,
            variables,
            tool_name=tool_name,
        )
        users = _require_response_list(data.get("slackUsers"), field_name="slackUsers", tool_name=tool_name)

        compact_users: list[dict[str, Any]] = []
        for user in users:
            if not isinstance(user, dict):
                raise ToolError("slackUsers[] response is malformed", tool_name=tool_name)
            user_id = _require_structured_text(user.get("id"), field_name="slackUsers.id", tool_name=tool_name)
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
    except Exception as e:  # noqa: BLE001
        _raise_slack_tool_error(e, tool_name=tool_name, action="find Slack users")


@depends_on_client("graphql")
@tool(
    name="get_slack_channel_history",
    label="Get Slack Channel History",
    description=(
        "Get recent message history for a Slack conversation. "
        "Returns {conversation_id, messages: [{ts, user, text, ...}], has_more, next_cursor}."
    ),
    tags=["slack", "history", "messages", "graphql"],
    group="Slack",
    icon="slack",
    source_type="slack",
)
async def get_slack_channel_history(
    channel: SlackChannel,
    limit: SlackHistoryLimit = 50,
    cursor: SlackCursor | None = None,
    oldest: SlackTimestamp | None = None,
    latest: SlackTimestamp | None = None,
) -> dict[str, Any]:
    """
    Get recent message history for a Slack channel or conversation.

    Args:
        channel: Channel name (e.g. "general") or conversation ID (C.../D.../G...).
        limit: Max messages to return. Must be a positive integer.
        cursor: Pagination cursor from a previous response's next_cursor.
        oldest: Only return messages after this Slack ts (epoch format, e.g. "1234567890.123456").
        latest: Only return messages before this Slack ts (epoch format, e.g. "1234567890.123456").
    """
    tool_name = "get_slack_channel_history"
    channel_value = _validate_channel(channel, tool_name=tool_name)
    limit = _validate_int_range(
        limit,
        field_name="limit",
        minimum=1,
        maximum=MAX_SLACK_HISTORY_LIMIT,
        tool_name=tool_name,
    )
    cursor = _optional_structured_text(
        cursor, field_name="cursor", tool_name=tool_name, max_chars=MAX_SLACK_CURSOR_CHARS
    )
    oldest = _validate_optional_slack_ts(oldest, field_name="oldest", tool_name=tool_name)
    latest = _validate_optional_slack_ts(latest, field_name="latest", tool_name=tool_name)

    variables: dict[str, Any] = {
        "channel": channel_value,
        "limit": limit,
    }
    if cursor:
        variables["cursor"] = cursor
    if oldest:
        variables["oldest"] = oldest
    if latest:
        variables["latest"] = latest

    try:
        data = await _execute_slack_graphql(
            "SlackChannelHistory",
            SLACK_CHANNEL_HISTORY_QUERY,
            variables,
            tool_name=tool_name,
        )
        history = _require_response_object(
            data.get("slackChannelHistory"), field_name="slackChannelHistory", tool_name=tool_name
        )
        messages = _require_response_list(
            history.get("messages"), field_name="slackChannelHistory.messages", tool_name=tool_name
        )
        conversation_id = _require_structured_text(
            history.get("conversation_id"), field_name="slackChannelHistory.conversation_id", tool_name=tool_name
        )
        return {
            "conversation_id": conversation_id,
            "thread_ts": history.get("thread_ts"),
            "messages": _compact_slack_messages(
                messages, field_name="slackChannelHistory.messages", tool_name=tool_name
            ),
            "has_more": bool(history.get("has_more", False)),
            "next_cursor": history.get("next_cursor"),
        }
    except Exception as e:  # noqa: BLE001
        error_msg = _safe_error_message(e)
        if "channel_not_found" in error_msg.lower():
            raise ToolError(
                "Slack conversation not found. Use list_slack_channels and pass the "
                "conversation id (for example C123...) or a valid channel name.",
                tool_name=tool_name,
            ) from e
        if "not connected" in error_msg.lower():
            raise ToolError(
                "User does not have Slack integration connected. Please connect Slack in Settings.",
                tool_name=tool_name,
            ) from e
        _raise_slack_tool_error(e, tool_name=tool_name, action="fetch Slack channel history")


@depends_on_client("graphql")
@tool(
    name="get_slack_thread_replies",
    label="Get Slack Thread Replies",
    description=(
        "Get replies for a Slack thread in a conversation. "
        "Returns {conversation_id, thread_ts, messages: [{ts, user, text, ...}], has_more, next_cursor}."
    ),
    tags=["slack", "thread", "history", "messages", "graphql"],
    group="Slack",
    icon="slack",
    source_type="slack",
)
async def get_slack_thread_replies(
    channel: SlackChannel,
    thread_ts: SlackTimestamp,
    limit: SlackHistoryLimit = 50,
    cursor: SlackCursor | None = None,
    oldest: SlackTimestamp | None = None,
    latest: SlackTimestamp | None = None,
) -> dict[str, Any]:
    """
    Get replies for a Slack thread.

    Args:
        channel: Channel name or conversation ID containing the thread.
        thread_ts: Thread timestamp (ts field) of the parent message from channel history.
        limit: Max replies to return. Must be a positive integer.
        cursor: Pagination cursor from a previous response's next_cursor.
        oldest: Only return replies after this Slack ts (epoch format, e.g. "1234567890.123456").
        latest: Only return replies before this Slack ts (epoch format, e.g. "1234567890.123456").
    """
    tool_name = "get_slack_thread_replies"
    channel_value = _validate_channel(channel, tool_name=tool_name)
    thread_ts = _validate_slack_ts(thread_ts, field_name="thread_ts", tool_name=tool_name)
    limit = _validate_int_range(
        limit,
        field_name="limit",
        minimum=1,
        maximum=MAX_SLACK_HISTORY_LIMIT,
        tool_name=tool_name,
    )
    cursor = _optional_structured_text(
        cursor, field_name="cursor", tool_name=tool_name, max_chars=MAX_SLACK_CURSOR_CHARS
    )
    oldest = _validate_optional_slack_ts(oldest, field_name="oldest", tool_name=tool_name)
    latest = _validate_optional_slack_ts(latest, field_name="latest", tool_name=tool_name)

    variables: dict[str, Any] = {
        "channel": channel_value,
        "thread_ts": thread_ts,
        "limit": limit,
    }
    if cursor:
        variables["cursor"] = cursor
    if oldest:
        variables["oldest"] = oldest
    if latest:
        variables["latest"] = latest

    try:
        data = await _execute_slack_graphql(
            "SlackThreadReplies",
            SLACK_THREAD_REPLIES_QUERY,
            variables,
            tool_name=tool_name,
        )
        replies = _require_response_object(
            data.get("slackThreadReplies"), field_name="slackThreadReplies", tool_name=tool_name
        )
        messages = _require_response_list(
            replies.get("messages"), field_name="slackThreadReplies.messages", tool_name=tool_name
        )
        conversation_id = _require_structured_text(
            replies.get("conversation_id"), field_name="slackThreadReplies.conversation_id", tool_name=tool_name
        )
        return {
            "conversation_id": conversation_id,
            "thread_ts": replies.get("thread_ts", thread_ts),
            "messages": _compact_slack_messages(
                messages, field_name="slackThreadReplies.messages", tool_name=tool_name
            ),
            "has_more": bool(replies.get("has_more", False)),
            "next_cursor": replies.get("next_cursor"),
        }
    except Exception as e:  # noqa: BLE001
        error_msg = _safe_error_message(e)
        if "channel_not_found" in error_msg.lower():
            raise ToolError(
                "Slack conversation not found. Use list_slack_channels and pass the "
                "conversation id (for example C123...) or a valid channel name.",
                tool_name=tool_name,
            ) from e
        if "not connected" in error_msg.lower():
            raise ToolError(
                "User does not have Slack integration connected. Please connect Slack in Settings.",
                tool_name=tool_name,
            ) from e
        _raise_slack_tool_error(e, tool_name=tool_name, action="fetch Slack thread replies")


@depends_on_client("graphql")
@tool(
    agent=MAIN_AGENT_NAME,
    name="post_meeting_notes_to_slack",
    label="Post Meeting Notes",
    description=(
        "Post meeting notes to a Slack channel. Requires a note UUID and channel name. "
        "Returns {success, note_uuid, note, channel}."
    ),
    tags=["slack", "notes", "meeting", "post", "graphql"],
    group="Slack",
    icon="slack",
    source_type="slack",
    require_approval=True,
)
async def post_meeting_notes_to_slack(
    note_uuid: SlackNoteUuid,
    channel: SlackChannel,
    body: SlackMessageText | None = None,
) -> dict[str, Any]:
    """
    Post meeting notes to a Slack channel.

    Args:
        note_uuid: UUID of the note to post.
        channel: Slack channel name (e.g. "general") or conversation ID.
        body: Custom body text. If omitted, uses note content.
    """
    tool_name = "post_meeting_notes_to_slack"
    note_uuid = _require_structured_text(
        note_uuid,
        field_name="note_uuid",
        tool_name=tool_name,
        max_chars=MAX_SLACK_NOTE_UUID_CHARS,
    )
    body = _optional_text(body, field_name="body", tool_name=tool_name, max_chars=MAX_SLACK_MESSAGE_CHARS)

    channel_name = _validate_channel(channel, tool_name=tool_name)

    payload = {
        "noteUuid": note_uuid,
        "channel": channel_name,
    }
    if body is not None:
        payload["body"] = body
    variables = {"input": payload}

    try:
        data = await _execute_slack_graphql(
            "PostNoteToSlack",
            POST_NOTE_TO_SLACK_MUTATION,
            variables,
            tool_name=tool_name,
        )
        result = _require_response_object(
            data.get("postNoteToSlack"), field_name="postNoteToSlack", tool_name=tool_name
        )
        return {
            "success": True,
            "note_uuid": note_uuid,
            "note": result.get("note"),
            "channel": channel_name,
        }
    except Exception as e:  # noqa: BLE001
        error_msg = _safe_error_message(e)
        if "not integrated to slack" in error_msg.lower():
            raise ToolError(
                "User does not have Slack integration connected. Please connect Slack in Settings.",
                tool_name=tool_name,
            ) from e
        if "already posted" in error_msg:
            raise ToolError(
                "This note has already been posted to Slack.",
                tool_name=tool_name,
            ) from e
        _raise_slack_tool_error(e, tool_name=tool_name, action="post notes to Slack")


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

    try:
        data = await _execute_slack_graphql(
            "SendSlackMessage",
            SEND_SLACK_MESSAGE_MUTATION,
            variables,
            tool_name=tool_name,
        )
        result = _require_response_object(
            data.get("sendSlackMessage"), field_name="sendSlackMessage", tool_name=tool_name
        )

        if not result.get("ok"):
            error = result.get("error", "Unknown error")
            raise ToolError(
                f"Slack API error: {error}",
                tool_name=tool_name,
            )

        return {
            "success": True,
            "ts": result.get("ts"),
            "channel": result.get("channel"),
            "user": result.get("user"),
            "text": text,
            "scheduled": bool(result.get("scheduled")),
            "scheduled_message_id": result.get("scheduled_message_id"),
            "scheduled_at": result.get("scheduledAt"),
            "thread_ts": variables["input"].get("thread_ts"),
        }
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        _raise_slack_tool_error(e, tool_name=tool_name, action="send Slack message")


@depends_on_client("graphql")
@tool(
    agent=MAIN_AGENT_NAME,
    name="send_slack_message",
    label="Send Slack Message",
    description=(
        "Send a Slack message, upload files, or add a reaction. "
        "Set action='message', 'upload_files', or 'reaction' to make the mode explicit. "
        "For messages: provide channel + text. "
        "For file uploads: set action='upload_files' and provide file_ids from prior tool results. "
        "For reactions: provide channel + reaction_emoji + message_ts (text is ignored). "
        "For person-name requests, use find_slack_users first, then pass the resolved user id."
    ),
    tags=["slack", "message", "send", "dm", "reaction", "file", "graphql"],
    group="Slack",
    icon="slack",
    source_type="slack",
    require_approval=True,
)
async def send_slack_message(
    channel: SlackChannel,
    text: SlackMessageText | None = None,
    thread_ts: SlackTimestamp | None = None,
    scheduled_at: SlackScheduledAt | None = None,
    file_ids: SlackFileIdList | None = None,
    reaction_emoji: SlackReactionName | None = None,
    message_ts: SlackTimestamp | None = None,
    action: SlackSendAction = "message",
) -> dict[str, Any]:
    """
    Send a message, upload files, or add a reaction in Slack.

    Args:
        channel: Channel name ("general"), conversation ID (C.../D.../G...), or user ID (U.../W...) for 1:1 DM.
        text: Message content. Supports Slack mrkdwn formatting. Required for messages, optional with file uploads.
        thread_ts: Thread timestamp to reply to. Use the ts value from a message in channel history.
        scheduled_at: ISO 8601 datetime for future delivery (e.g. "2026-02-13T14:00:00Z").
        file_ids: File IDs (from prior tool results) to upload alongside the message.
        reaction_emoji: Emoji name without colons (e.g. "thumbsup") to react to a message. Requires message_ts.
        message_ts: Timestamp of the message to react to. Required when reaction_emoji is set.
        action: Operation mode. Use "message" for text messages, "upload_files" for files, or "reaction" for emoji.
    """
    tool_name = "send_slack_message"
    channel_value = _validate_channel(channel, tool_name=tool_name)
    text_value = _optional_text(
        text,
        field_name="text",
        tool_name=tool_name,
        max_chars=MAX_SLACK_MESSAGE_CHARS,
    )
    thread_value = _validate_optional_slack_ts(thread_ts, field_name="thread_ts", tool_name=tool_name)
    message_ts_value = _validate_optional_slack_ts(message_ts, field_name="message_ts", tool_name=tool_name)
    file_values = _validate_file_ids(file_ids, tool_name=tool_name)
    reaction_value = _optional_structured_text(
        reaction_emoji,
        field_name="reaction_emoji",
        tool_name=tool_name,
        max_chars=MAX_SLACK_REACTION_CHARS,
    )
    scheduled_at_text = _optional_structured_text(
        scheduled_at,
        field_name="scheduled_at",
        tool_name=tool_name,
        max_chars=MAX_SLACK_SCHEDULED_AT_CHARS,
    )
    action_value = action
    if action_value not in ("message", "upload_files", "reaction"):
        raise ToolError("action must be one of: message, upload_files, reaction", tool_name=tool_name)

    # --- Reaction mode ---
    if action_value == "reaction":
        if text_value or file_values or thread_value or scheduled_at_text:
            raise ToolError(
                "reaction mode cannot be combined with text, file_ids, thread_ts, or scheduled_at",
                tool_name=tool_name,
            )
        if not reaction_value:
            raise ToolError("reaction_emoji is required when action is reaction", tool_name=tool_name)
        if ":" in reaction_value:
            raise ToolError("reaction_emoji must be an emoji name without colons", tool_name=tool_name)
        if any(char.isspace() for char in reaction_value):
            raise ToolError("reaction_emoji cannot contain whitespace", tool_name=tool_name)
        if not message_ts_value:
            raise ToolError("message_ts is required when action is reaction", tool_name=tool_name)

        return await _add_slack_reaction(
            channel=channel_value,
            emoji=reaction_value,
            message_ts=message_ts_value,
        )

    if reaction_value or message_ts_value:
        raise ToolError(
            "reaction_emoji and message_ts can only be used when action is reaction",
            tool_name=tool_name,
        )

    # --- Message / file mode ---
    has_files = bool(file_values)
    has_text = bool(text_value)

    if action_value == "message" and has_files:
        raise ToolError("file_ids can only be used when action is upload_files", tool_name=tool_name)
    if action_value == "upload_files" and not has_files:
        raise ToolError("file_ids are required when action is upload_files", tool_name=tool_name)
    if action_value == "message" and not has_text:
        raise ToolError("text is required when action is message", tool_name=tool_name)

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
            channel=channel_value,
            file_ids=file_values,
            thread_ts=thread_value,
            initial_comment=text_value if has_text else None,
        )

    # If we uploaded files with a comment, the message was sent with the upload.
    if file_results and has_text:
        return {
            "success": True,
            "channel": channel_value,
            "text": text_value if has_text else None,
            "files": file_results,
        }

    # If files only (no text), return upload results.
    if file_results and not has_text:
        return {
            "success": True,
            "channel": channel_value,
            "files": file_results,
        }

    # Standard message send (no files).
    scheduled_at_value = (
        _validate_scheduled_at(scheduled_at_text, tool_name=tool_name) if scheduled_at_text is not None else None
    )
    return await _send_slack_message_via_graphql(
        channel=channel_value,
        text=text_value,
        thread_ts=thread_value,
        scheduled_at=scheduled_at_value,
        tool_name=tool_name,
    )


async def _add_slack_reaction(
    *,
    channel: str,
    emoji: str,
    message_ts: str,
) -> dict[str, Any]:
    """Add a reaction emoji to a Slack message."""
    variables = {
        "input": {
            "channel": channel,
            "name": emoji,
            "timestamp": message_ts,
        }
    }
    try:
        data = await _execute_slack_graphql(
            "SlackAddReaction",
            SLACK_ADD_REACTION_MUTATION,
            variables,
            tool_name="send_slack_message",
        )
        result = _require_response_object(
            data.get("slackAddReaction"), field_name="slackAddReaction", tool_name="send_slack_message"
        )
        if not result.get("ok"):
            error = result.get("error", "Unknown error")
            raise ToolError(f"Slack API error: {error}", tool_name="send_slack_message")

        return {"success": True, "channel": channel, "reaction": emoji, "message_ts": message_ts}
    except ToolError:
        raise
    except Exception as e:  # noqa: BLE001
        _raise_slack_tool_error(e, tool_name="send_slack_message", action="add Slack reaction")


async def _upload_slack_files(
    *,
    channel: str,
    file_ids: list[str],
    thread_ts: str | None,
    initial_comment: str | None,
) -> list[dict[str, Any]]:
    """Resolve file IDs and upload them to a Slack channel."""
    attachments = await resolve_file_attachments(file_ids, tool_name="send_slack_message")
    if not attachments:
        raise ToolError("No valid files to upload", tool_name="send_slack_message")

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

        try:
            data = await _execute_slack_graphql(
                "SlackUploadFile",
                SLACK_UPLOAD_FILE_MUTATION,
                variables,
                tool_name="send_slack_message",
            )
            result = _require_response_object(
                data.get("slackUploadFile"), field_name="slackUploadFile", tool_name="send_slack_message"
            )
            if not result.get("ok"):
                error = result.get("error", "Unknown error")
                raise ToolError(
                    f"Slack file upload error after {len(results)} successful upload(s): {error}",
                    tool_name="send_slack_message",
                    details={"uploaded_files": results},
                    is_retryable=False,
                )

            file_info = result.get("file", {})
            results.append(
                _prune_empty(
                    {
                        "file_id": file_info.get("id"),
                        "name": file_info.get("name", attachment["name"]),
                        "permalink": file_info.get("permalink"),
                    }
                )
            )
        except ToolError:
            raise
        except Exception as e:  # noqa: BLE001
            error_msg = _safe_error_message(e)
            if "not integrated to slack" in error_msg.lower() or "not connected" in error_msg.lower():
                raise ToolError(
                    "User does not have Slack integration connected. Please connect Slack in Settings.",
                    tool_name="send_slack_message",
                ) from e
            logger.error(f"Failed to upload file to Slack: {error_msg}")
            raise ToolError(
                f"Failed to upload file after {len(results)} successful upload(s): {error_msg}",
                tool_name="send_slack_message",
                details={"uploaded_files": results},
                is_retryable=False,
            ) from e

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
    source_type="slack",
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
    query = _require_text(query, field_name="query", tool_name=tool_name, max_chars=MAX_SLACK_QUERY_CHARS)
    count = _validate_int_range(
        count,
        field_name="count",
        minimum=1,
        maximum=MAX_SLACK_SEARCH_LIMIT,
        tool_name=tool_name,
    )
    cursor = _optional_structured_text(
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

    try:
        data = await _execute_slack_graphql(
            "SlackSearchMessages",
            SLACK_SEARCH_MESSAGES_QUERY,
            variables,
            tool_name=tool_name,
        )
        result = _require_response_object(
            data.get("slackSearchMessages"), field_name="slackSearchMessages", tool_name=tool_name
        )
        messages = _require_response_list(
            result.get("messages"), field_name="slackSearchMessages.messages", tool_name=tool_name
        )

        compact_messages = []
        for msg in messages:
            if not isinstance(msg, dict):
                raise ToolError("slackSearchMessages.messages[] response is malformed", tool_name=tool_name)
            compact_messages.append(
                {
                    "ts": msg.get("ts"),
                    "text": _truncate_text(msg.get("text")),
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
    except Exception as e:  # noqa: BLE001
        _raise_slack_tool_error(e, tool_name=tool_name, action="search Slack messages")
