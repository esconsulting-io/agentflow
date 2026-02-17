"""
Slack Tools

GraphQL-based tools for interacting with Slack via the Syncly API.
These tools interact with the Slack endpoints defined in the API's GraphQL schema.
"""

from typing import Any
import logging

from framework.decorators import tool
from framework.base_client import depends_on_client
from framework.exceptions import ToolError
from tools.internal.graphql_helper import execute_graphql

logger = logging.getLogger(__name__)

# ---------- GraphQL Documents ----------

SLACK_CHANNELS_QUERY = """
query SlackConversations($includeDirectMessages: Boolean) {
  slackConversations(includeDirectMessages: $includeDirectMessages) {
    id
    name
    is_private
    is_general
    is_shared
    is_member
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

# This mutation will be added to Syncly API in extend-slack-api phase
SEND_SLACK_MESSAGE_MUTATION = """
mutation SendSlackMessage($input: SendSlackMessageInput!) {
  sendSlackMessage(input: $input) {
    ok
    ts
    channel
    error
  }
}
"""


# ---------- Tools ----------


@depends_on_client("graphql")
@tool(
    name="list_slack_channels",
    label="List Slack Channels",
    description="List Slack conversations the user is a member of, including channels and optional DMs.",
    tags=["slack", "channels", "list", "graphql"],
    group="Slack",
    icon="slack",
    icon_type="custom",
    source_type="slack",
)
async def list_slack_channels(
    include_direct_messages: bool = True,
) -> list[dict[str, Any]]:
    """
    List Slack channels the user is a member of.

    Returns:
        list[dict]: List of Slack conversations with id, name, is_private, is_general, is_shared, is_member
    """
    variables = {"includeDirectMessages": include_direct_messages}

    try:
        data = await execute_graphql(
            "SlackConversations",
            SLACK_CHANNELS_QUERY,
            variables,
            tool_name="list_slack_channels",
        )
        channels = data.get("slackConversations", [])
        return channels
    except Exception as e:
        logger.error(f"Failed to list Slack channels: {e}")
        raise ToolError(
            f"Failed to list Slack channels: {str(e)}",
            tool_name="list_slack_channels",
        )


@depends_on_client("graphql")
@tool(
    name="post_meeting_notes_to_slack",
    label="Post Meeting Notes",
    description="Post meeting notes to a Slack channel. Requires a note UUID and channel name.",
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
        note_uuid: UUID of the note to post
        channel: Slack channel name (e.g., "#general" or "general")
        body: Optional custom body text (if not provided, uses note content)

    Returns:
        dict: Result with posted note information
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
            )
        if "already posted" in error_msg:
            raise ToolError(
                "This note has already been posted to Slack.",
                tool_name="post_meeting_notes_to_slack",
            )
        logger.error(f"Failed to post notes to Slack: {e}")
        raise ToolError(
            f"Failed to post notes to Slack: {error_msg}",
            tool_name="post_meeting_notes_to_slack",
        )


@depends_on_client("graphql")
@tool(
    name="send_slack_message",
    label="Send Slack Message",
    description="Send a message to a Slack channel, conversation ID, or user ID for DM.",
    tags=["slack", "message", "send", "graphql"],
    group="Slack",
    icon="slack",
    icon_type="custom",
    source_type="slack",
)
async def send_slack_message(
    channel: str,
    text: str,
    thread_ts: str | None = None,
) -> dict[str, Any]:
    """
    Send a message to a Slack channel.

    Args:
        channel: Slack channel name or ID (e.g., "#general", "general", or "C1234567890")
        text: Message text to send (supports Slack mrkdwn formatting)
        thread_ts: Optional thread timestamp to reply to a thread

    Returns:
        dict: Result with ok status, message timestamp, and channel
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

    # Clean channel name (remove # if present for non-ID channels)
    channel_value = channel.strip()
    if channel_value.startswith("#"):
        channel_value = channel_value[1:]

    variables: dict[str, Any] = {
        "input": {
            "channel": channel_value,
            "text": text.strip(),
        }
    }

    if thread_ts:
        variables["input"]["thread_ts"] = thread_ts.strip()

    try:
        data = await execute_graphql(
            "SendSlackMessage",
            SEND_SLACK_MESSAGE_MUTATION,
            variables,
            tool_name="send_slack_message",
        )
        result = data.get("sendSlackMessage", {})

        if not result.get("ok"):
            error = result.get("error", "Unknown error")
            raise ToolError(
                f"Slack API error: {error}",
                tool_name="send_slack_message",
            )

        return {
            "success": True,
            "ts": result.get("ts"),
            "channel": result.get("channel"),
            "text": text.strip(),
            "thread_ts": variables["input"].get("thread_ts"),
        }
    except ToolError:
        raise
    except Exception as e:
        error_msg = str(e)
        if "not integrated to Slack" in error_msg.lower():
            raise ToolError(
                "User does not have Slack integration connected. Please connect Slack in Settings.",
                tool_name="send_slack_message",
            )
        logger.error(f"Failed to send Slack message: {e}")
        raise ToolError(
            f"Failed to send Slack message: {error_msg}",
            tool_name="send_slack_message",
        )
