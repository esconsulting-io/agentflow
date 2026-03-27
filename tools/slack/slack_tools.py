"""
Slack Tools

GraphQL-based tools for interacting with Slack via the Syncly API.
These tools interact with the Slack endpoints defined in the API's GraphQL schema.
"""

import logging
from datetime import datetime, timezone
from typing import Any

from framework.base_client import depends_on_client
from framework.decorators import tool
from framework.exceptions import ToolError
from tools.internal.graphql_helper import execute_graphql

logger = logging.getLogger(__name__)


def _normalize_scheduled_at(value: str, *, tool_name: str) -> str:
    trimmed = value.strip()
    if not trimmed:
        raise ToolError(
            "scheduled_at must be a non-empty ISO 8601 datetime",
            tool_name=tool_name,
        )

    try:
        parsed = datetime.fromisoformat(trimmed.replace("Z", "+00:00"))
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


# ---------- GraphQL Documents ----------

SLACK_CHANNELS_QUERY = """
query SlackConversations($includeDirectMessages: Boolean) {
  slackConversations(includeDirectMessages: $includeDirectMessages) {
    id
    name
    is_private
    conversation_type
    dm_user_id
    is_general
    is_shared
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
      blocks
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
      blocks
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


# ---------- Tools ----------


@depends_on_client("graphql")
@tool(
    name="list_slack_channels",
    label="List Slack Channels",
    description=(
        "List Slack destinations with compact output. By default this returns channels only. "
        "Set include_direct_messages=true to include 1:1 DMs. Group DMs are excluded unless include_group_direct_messages=true. "
        "For person-name requests, use find_slack_users + send_slack_message (with user id)."
    ),
    tags=["slack", "channels", "list", "graphql"],
    group="Slack",
    icon="slack",
    icon_type="custom",
    source_type="slack",
)
async def list_slack_channels(
    include_direct_messages: bool = False,
    include_group_direct_messages: bool = False,
    query: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    """
    List Slack destinations the user is a member of.

    Args:
        include_direct_messages: Include 1:1 DMs in results.
        include_group_direct_messages: Include group DMs in results.
        query: Filter channels by name.
        limit: Max channels to return. Must be a positive integer, max 200.
    """
    if not isinstance(limit, int) or limit <= 0:
        raise ToolError(
            "limit must be a positive integer",
            tool_name="list_slack_channels",
        )

    variables = {
        # Group DMs are part of Slack direct-message conversation families.
        "includeDirectMessages": include_direct_messages or include_group_direct_messages
    }

    try:
        data = await execute_graphql(
            "SlackConversations",
            SLACK_CHANNELS_QUERY,
            variables,
            tool_name="list_slack_channels",
        )
        channels = data.get("slackConversations", [])
        if not isinstance(channels, list):
            return []

        normalized_query = query.strip().lower() if isinstance(query, str) and query.strip() else ""
        result_limit = min(limit, 200)

        def normalize_conversation_type(raw_channel: dict[str, Any]) -> str:
            channel_name = str(raw_channel.get("name", "")).lower()

            conversation_type = raw_channel.get("conversation_type")
            if isinstance(conversation_type, str) and conversation_type.strip():
                normalized_type = conversation_type.strip().lower()
                if normalized_type == "direct_message" and channel_name.startswith("mpdm-"):
                    return "group_direct_message"
                return normalized_type

            # Defensive normalization in case the API omitted conversation_type.
            channel_id = str(raw_channel.get("id", "")).upper()
            dm_user_id = str(raw_channel.get("dm_user_id", "")).upper()
            if channel_name.startswith("mpdm-"):
                return "group_direct_message"
            if dm_user_id.startswith(("U", "W")) or channel_id.startswith("D"):
                return "direct_message"
            if bool(raw_channel.get("is_private")):
                return "private_channel"
            return "public_channel"

        compact_channels: list[dict[str, Any]] = []
        for raw_channel in channels:
            if not isinstance(raw_channel, dict):
                continue

            channel_id = str(raw_channel.get("id", "")).strip()
            channel_name = str(raw_channel.get("name", "")).strip()
            if not channel_id or not channel_name:
                continue

            conversation_type = normalize_conversation_type(raw_channel)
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

            if normalized_query:
                searchable_values = [
                    compact_channel["id"],
                    compact_channel["name"],
                    compact_channel["conversation_type"],
                    str(compact_channel.get("dm_user_id") or ""),
                ]
                if not any(normalized_query in str(value).lower() for value in searchable_values):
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

        return compact_channels[:result_limit]
    except Exception as e:
        logger.error(f"Failed to list Slack channels: {e}")
        raise ToolError(
            f"Failed to list Slack channels: {str(e)}",
            tool_name="list_slack_channels",
        ) from e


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
    icon_type="custom",
    source_type="slack",
)
async def find_slack_users(
    query: str,
    limit: int = 10,
) -> list[dict[str, Any]]:
    """
    Find Slack users for identity disambiguation before direct messages.

    Args:
        query: Display name, real name, username, or email to search for.
        limit: Max users to return. Must be a positive integer, max 50.
    """
    if not query or not query.strip():
        raise ToolError(
            "query is required",
            tool_name="find_slack_users",
        )
    if not isinstance(limit, int) or limit <= 0:
        raise ToolError(
            "limit must be a positive integer",
            tool_name="find_slack_users",
        )

    variables: dict[str, Any] = {
        "query": query.strip(),
        "limit": min(limit, 50),
    }

    try:
        data = await execute_graphql(
            "SlackUsers",
            SLACK_USERS_QUERY,
            variables,
            tool_name="find_slack_users",
        )
        users = data.get("slackUsers", [])
        if not isinstance(users, list):
            return []

        return [
            {
                "id": user.get("id"),
                "display_name": user.get("display_name"),
                "real_name": user.get("real_name"),
                "name": user.get("name"),
                "email": user.get("email"),
            }
            for user in users
            if isinstance(user, dict) and user.get("id")
        ]
    except Exception as e:
        error_msg = str(e)
        if "not connected" in error_msg.lower():
            raise ToolError(
                "User does not have Slack integration connected. Please connect Slack in Settings.",
                tool_name="find_slack_users",
            ) from e
        logger.error(f"Failed to find Slack users: {e}")
        raise ToolError(
            f"Failed to find Slack users: {error_msg}",
            tool_name="find_slack_users",
        ) from e


@depends_on_client("graphql")
@tool(
    name="get_slack_channel_history",
    label="Get Slack Channel History",
    description="Get recent message history for a Slack conversation. Returns {conversation_id, messages: [{ts, user, text, ...}], has_more, next_cursor}.",
    tags=["slack", "history", "messages", "graphql"],
    group="Slack",
    icon="slack",
    icon_type="custom",
    source_type="slack",
)
async def get_slack_channel_history(
    channel: str,
    limit: int = 50,
    cursor: str | None = None,
    oldest: str | None = None,
    latest: str | None = None,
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
    if not channel or not channel.strip():
        raise ToolError(
            "channel is required",
            tool_name="get_slack_channel_history",
        )
    if not isinstance(limit, int) or limit <= 0:
        raise ToolError(
            "limit must be a positive integer",
            tool_name="get_slack_channel_history",
        )

    channel_value = channel.strip()
    if channel_value.startswith("#"):
        channel_value = channel_value[1:]

    variables: dict[str, Any] = {
        "channel": channel_value,
        "limit": min(limit, 1000),
    }
    if cursor and cursor.strip():
        variables["cursor"] = cursor.strip()
    if oldest and oldest.strip():
        variables["oldest"] = oldest.strip()
    if latest and latest.strip():
        variables["latest"] = latest.strip()

    try:
        data = await execute_graphql(
            "SlackChannelHistory",
            SLACK_CHANNEL_HISTORY_QUERY,
            variables,
            tool_name="get_slack_channel_history",
        )
        history = data.get("slackChannelHistory", {}) or {}
        return {
            "conversation_id": history.get("conversation_id", channel_value),
            "thread_ts": history.get("thread_ts"),
            "messages": history.get("messages", []),
            "has_more": bool(history.get("has_more", False)),
            "next_cursor": history.get("next_cursor"),
        }
    except Exception as e:
        error_msg = str(e)
        if "channel_not_found" in error_msg.lower():
            raise ToolError(
                "Slack conversation not found. Use list_slack_channels and pass the conversation id (for example C123...) or a valid channel name.",
                tool_name="get_slack_channel_history",
            ) from e
        if "not connected" in error_msg.lower():
            raise ToolError(
                "User does not have Slack integration connected. Please connect Slack in Settings.",
                tool_name="get_slack_channel_history",
            ) from e
        logger.error(f"Failed to fetch Slack channel history: {e}")
        raise ToolError(
            f"Failed to fetch Slack channel history: {error_msg}",
            tool_name="get_slack_channel_history",
        ) from e


@depends_on_client("graphql")
@tool(
    name="get_slack_thread_replies",
    label="Get Slack Thread Replies",
    description="Get replies for a Slack thread in a conversation. Returns {conversation_id, thread_ts, messages: [{ts, user, text, ...}], has_more, next_cursor}.",
    tags=["slack", "thread", "history", "messages", "graphql"],
    group="Slack",
    icon="slack",
    icon_type="custom",
    source_type="slack",
)
async def get_slack_thread_replies(
    channel: str,
    thread_ts: str,
    limit: int = 50,
    cursor: str | None = None,
    oldest: str | None = None,
    latest: str | None = None,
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
    if not channel or not channel.strip():
        raise ToolError(
            "channel is required",
            tool_name="get_slack_thread_replies",
        )
    if not thread_ts or not thread_ts.strip():
        raise ToolError(
            "thread_ts is required",
            tool_name="get_slack_thread_replies",
        )
    if not isinstance(limit, int) or limit <= 0:
        raise ToolError(
            "limit must be a positive integer",
            tool_name="get_slack_thread_replies",
        )

    channel_value = channel.strip()
    if channel_value.startswith("#"):
        channel_value = channel_value[1:]

    variables: dict[str, Any] = {
        "channel": channel_value,
        "thread_ts": thread_ts.strip(),
        "limit": min(limit, 1000),
    }
    if cursor and cursor.strip():
        variables["cursor"] = cursor.strip()
    if oldest and oldest.strip():
        variables["oldest"] = oldest.strip()
    if latest and latest.strip():
        variables["latest"] = latest.strip()

    try:
        data = await execute_graphql(
            "SlackThreadReplies",
            SLACK_THREAD_REPLIES_QUERY,
            variables,
            tool_name="get_slack_thread_replies",
        )
        replies = data.get("slackThreadReplies", {}) or {}
        return {
            "conversation_id": replies.get("conversation_id", channel_value),
            "thread_ts": replies.get("thread_ts", thread_ts.strip()),
            "messages": replies.get("messages", []),
            "has_more": bool(replies.get("has_more", False)),
            "next_cursor": replies.get("next_cursor"),
        }
    except Exception as e:
        error_msg = str(e)
        if "channel_not_found" in error_msg.lower():
            raise ToolError(
                "Slack conversation not found. Use list_slack_channels and pass the conversation id (for example C123...) or a valid channel name.",
                tool_name="get_slack_thread_replies",
            ) from e
        if "not connected" in error_msg.lower():
            raise ToolError(
                "User does not have Slack integration connected. Please connect Slack in Settings.",
                tool_name="get_slack_thread_replies",
            ) from e
        logger.error(f"Failed to fetch Slack thread replies: {e}")
        raise ToolError(
            f"Failed to fetch Slack thread replies: {error_msg}",
            tool_name="get_slack_thread_replies",
        ) from e


@depends_on_client("graphql")
@tool(
    name="post_meeting_notes_to_slack",
    label="Post Meeting Notes",
    description="Post meeting notes to a Slack channel. Requires a note UUID and channel name. Returns {success, note_uuid, channel}.",
    tags=["slack", "notes", "meeting", "post", "graphql"],
    group="Slack",
    icon="slack",
    icon_type="custom",
    source_type="slack",
)
async def post_meeting_notes_to_slack(
    note_uuid: str,
    channel: str,
    body: str | None = None,
) -> dict[str, Any]:
    """
    Post meeting notes to a Slack channel.

    Args:
        note_uuid: UUID of the note to post.
        channel: Slack channel name (e.g. "general") or conversation ID.
        body: Custom body text. If omitted, uses note content.
    """
    if not note_uuid or not note_uuid.strip():
        raise ToolError(
            "note_uuid is required",
            tool_name="post_meeting_notes_to_slack",
        )

    if not channel or not channel.strip():
        raise ToolError(
            "channel is required",
            tool_name="post_meeting_notes_to_slack",
        )

    # Clean channel name (remove # if present)
    channel_name = channel.strip().lstrip("#")

    variables = {
        "input": {
            "noteUuid": note_uuid.strip(),
            "channel": channel_name,
            "body": body.strip() if body else "",
        }
    }

    try:
        data = await execute_graphql(
            "PostNoteToSlack",
            POST_NOTE_TO_SLACK_MUTATION,
            variables,
            tool_name="post_meeting_notes_to_slack",
        )
        result = data.get("postNoteToSlack", {})
        return {
            "success": True,
            "note": result.get("note"),
            "channel": channel_name,
        }
    except Exception as e:
        error_msg = str(e)
        if "not integrated to Slack" in error_msg:
            raise ToolError(
                "User does not have Slack integration connected. Please connect Slack in Settings.",
                tool_name="post_meeting_notes_to_slack",
            ) from e
        if "already posted" in error_msg:
            raise ToolError(
                "This note has already been posted to Slack.",
                tool_name="post_meeting_notes_to_slack",
            ) from e
        logger.error(f"Failed to post notes to Slack: {e}")
        raise ToolError(
            f"Failed to post notes to Slack: {error_msg}",
            tool_name="post_meeting_notes_to_slack",
        ) from e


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
        data = await execute_graphql(
            "SendSlackMessage",
            SEND_SLACK_MESSAGE_MUTATION,
            variables,
            tool_name=tool_name,
        )
        result = data.get("sendSlackMessage", {})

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
    except Exception as e:
        error_msg = str(e)
        if "not integrated to slack" in error_msg.lower():
            raise ToolError(
                "User does not have Slack integration connected. Please connect Slack in Settings.",
                tool_name=tool_name,
            ) from e
        logger.error(f"Failed to send Slack message via {tool_name}: {e}")
        raise ToolError(
            f"Failed to send Slack message: {error_msg}",
            tool_name=tool_name,
        ) from e


@depends_on_client("graphql")
@tool(
    name="send_slack_message",
    label="Send Slack Message",
    description=(
        "Send or schedule a Slack message to a channel, conversation ID, or user ID (U.../W...) for 1:1 DM. "
        "For person-name requests, use find_slack_users first, then pass the resolved user id."
    ),
    tags=["slack", "message", "send", "dm", "graphql"],
    group="Slack",
    icon="slack",
    icon_type="custom",
    source_type="slack",
)
async def send_slack_message(
    channel: str,
    text: str,
    thread_ts: str | None = None,
    scheduled_at: str | None = None,
) -> dict[str, Any]:
    """
    Send or schedule a message to Slack.

    Args:
        channel: Channel name ("general"), conversation ID (C.../D.../G...), or user ID (U.../W...) for 1:1 DM.
        text: Message content. Supports Slack mrkdwn formatting.
        thread_ts: Thread timestamp to reply to. Use the ts value from a message in channel history.
        scheduled_at: ISO 8601 datetime for future delivery (e.g. "2026-02-13T14:00:00Z").
    """
    if not channel or not channel.strip():
        raise ToolError(
            "channel is required",
            tool_name="send_slack_message",
        )
    if not text or not text.strip():
        raise ToolError(
            "text is required",
            tool_name="send_slack_message",
        )

    channel_value = channel.strip()
    if channel_value.startswith("#"):
        channel_value = channel_value[1:]

    thread_value = thread_ts.strip() if thread_ts and thread_ts.strip() else None
    scheduled_at_value = (
        _normalize_scheduled_at(scheduled_at, tool_name="send_slack_message") if scheduled_at is not None else None
    )
    return await _send_slack_message_via_graphql(
        channel=channel_value,
        text=text.strip(),
        thread_ts=thread_value,
        scheduled_at=scheduled_at_value,
        tool_name="send_slack_message",
    )
