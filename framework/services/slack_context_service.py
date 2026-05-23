"""
Slack context service for enriching agent prompts with Slack channel history and user info.

Fetches Slack conversation history or user profiles via GraphQL and returns
per-entity payloads suitable for the context_aggregation pipeline.
"""

import asyncio
from html import escape
import logging
from typing import Any

from framework.utils.graphql_helper import execute_graphql

logger = logging.getLogger(__name__)

CHANNEL_HISTORY_QUERY = """
query SlackChannelHistory($channel: String!, $limit: Int) {
  slackChannelHistory(channel: $channel, limit: $limit) {
    conversation_id
    messages {
      ts
      text
      user
      subtype
    }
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
  }
}
"""

CONTEXT_HISTORY_LIMIT = 20
DIRECTORY_LIMIT = 500


def _xml_attr(value: Any) -> str:
    return escape(str(value or "").replace("\n", " ").strip(), quote=True)


def _xml_text(value: Any) -> str:
    return escape(str(value or ""), quote=False)


async def _fetch_user_directory() -> dict[str, dict[str, Any]]:
    """Fetch workspace user directory and return a {user_id: profile_dict} map."""
    try:
        data = await execute_graphql(
            "SlackUsers",
            SLACK_USERS_QUERY,
            {"limit": DIRECTORY_LIMIT},
            tool_name="slack_context_service",
        )
        users = data.get("slackUsers", [])
        if not isinstance(users, list):
            return {}

        directory: dict[str, dict[str, Any]] = {}
        for u in users:
            if not isinstance(u, dict) or not u.get("id"):
                continue
            directory[u["id"]] = u
        return directory
    except (ValueError, TypeError, RuntimeError) as exc:
        logger.warning(f"Failed to fetch Slack user directory: {exc}")
        return {}


def _resolve_display_name(directory: dict[str, dict[str, Any]], user_id: str) -> str:
    """Resolve a user ID to a display name from the directory, falling back to the raw ID."""
    profile = directory.get(user_id)
    if not profile:
        return user_id
    return profile.get("display_name") or profile.get("real_name") or profile.get("name") or user_id


async def _fetch_channel_context(
    channel_id: str,
    name: str,
    directory: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    """Fetch recent history for a channel/DM and format as an entity payload."""
    try:
        data = await execute_graphql(
            "SlackChannelHistory",
            CHANNEL_HISTORY_QUERY,
            {"channel": channel_id, "limit": CONTEXT_HISTORY_LIMIT},
            tool_name="slack_context_service",
        )
        history = data.get("slackChannelHistory", {}) or {}
        messages = history.get("messages", [])

        if not messages:
            return {
                "system": "slack",
                "type": "channel",
                "id": channel_id,
                "name": name,
                "content": f"Slack channel #{_xml_text(name)} ({_xml_text(channel_id)}) — no recent messages.",
            }

        lines = [f'<slack_channel id="{_xml_attr(channel_id)}" name="{_xml_attr(name)}">']
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            user_id = msg.get("user", "unknown")
            text = msg.get("text", "")
            if text:
                lines.append(f"[{_xml_text(_resolve_display_name(directory, user_id))}]: {_xml_text(text)}")
        lines.append("</slack_channel>")

        return {
            "system": "slack",
            "type": "channel",
            "id": channel_id,
            "name": name,
            "content": "\n".join(lines),
        }
    except (ValueError, TypeError, RuntimeError) as exc:
        logger.warning(f"Failed to fetch Slack channel context for {channel_id}: {exc}")
        return None


def _format_user_entity(user_id: str, name: str, profile: dict[str, Any]) -> dict[str, Any]:
    """Format a user profile dict into an entity payload."""
    lines = [f'<slack_user id="{_xml_attr(user_id)}" name="{_xml_attr(name)}">']
    if profile.get("real_name"):
        lines.append(f"- Real name: {_xml_text(profile['real_name'])}")
    if profile.get("display_name"):
        lines.append(f"- Display name: {_xml_text(profile['display_name'])}")
    if profile.get("email"):
        lines.append(f"- Email: {_xml_text(profile['email'])}")
    lines.append("</slack_user>")

    return {
        "system": "slack",
        "type": "user",
        "id": user_id,
        "name": name,
        "content": "\n".join(lines),
    }


def _entry_conversation_id(entry: dict[str, Any]) -> str:
    metadata = entry.get("metadata")
    if not isinstance(metadata, dict):
        return ""
    value = metadata.get("conversation_id")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return ""


async def _fetch_user_context(user_id: str, name: str) -> dict[str, Any] | None:
    """Fetch user profile info and format as an entity payload."""
    try:
        data = await execute_graphql(
            "SlackUsers",
            SLACK_USERS_QUERY,
            {"query": name, "limit": 5},
            tool_name="slack_context_service",
        )
        users = data.get("slackUsers", [])
        if not isinstance(users, list):
            return None

        matched = next((u for u in users if isinstance(u, dict) and u.get("id") == user_id), None)
        if not matched:
            return {
                "system": "slack",
                "type": "user",
                "id": user_id,
                "name": name,
                "content": f"Slack user {_xml_text(name)} ({_xml_text(user_id)}).",
            }

        return _format_user_entity(user_id, name, matched)
    except (ValueError, TypeError, RuntimeError) as exc:
        logger.warning(f"Failed to fetch Slack user context for {user_id}: {exc}")
        return None


async def get_slack_entity_contexts(
    context_ids: list[dict[str, str]],
) -> list[dict[str, Any]]:
    """
    Fetch Slack context as per-entity payloads suitable for context aggregation.

    Each entry in context_ids should have canonical context ref keys:
    ref_type, ref_id, and optional label/metadata.
    For channel/DM types: fetches recent message history with resolved user names.
    For user type: fetches user profile info.

    Returns a list of dicts:
      { system: "slack", type: "...", id: "...", name: "...", content: "..." }
    """
    if not context_ids:
        return []

    has_channels = any(
        isinstance(e, dict) and (e.get("ref_type") != "user" or bool(_entry_conversation_id(e))) for e in context_ids
    )
    directory = await _fetch_user_directory() if has_channels else {}

    channel_tasks = []
    seen_channel_ids: set[str] = set()
    user_entries = []

    def enqueue_channel_context(channel_id: str, name: str) -> None:
        if channel_id in seen_channel_ids:
            return
        seen_channel_ids.add(channel_id)
        channel_tasks.append(_fetch_channel_context(channel_id, name, directory))

    for entry in context_ids:
        if not isinstance(entry, dict):
            continue
        entry_type = entry.get("ref_type", "")
        entry_id = entry.get("ref_id", "")
        entry_name = entry.get("label", "")
        if not entry_id:
            continue

        if entry_type == "user":
            user_entries.append(entry)
            conversation_id = _entry_conversation_id(entry)
            if conversation_id:
                enqueue_channel_context(conversation_id, entry_name or entry_id)
        else:
            enqueue_channel_context(entry_id, entry_name)

    results = await asyncio.gather(*channel_tasks, return_exceptions=True)

    entities = []
    for result in results:
        if isinstance(result, dict):
            entities.append(result)
        elif isinstance(result, Exception):
            logger.warning(f"Slack context fetch task failed: {result}")

    for entry in user_entries:
        uid, uname = entry["ref_id"], entry.get("label", "")
        profile = directory.get(uid)
        if profile:
            entities.append(_format_user_entity(uid, uname, profile))
        else:
            result = await _fetch_user_context(uid, uname)
            if result:
                entities.append(result)

    return entities
