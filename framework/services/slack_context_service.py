"""
Slack context service for enriching agent prompts with Slack channel history and user info.

Fetches Slack conversation history or user profiles via GraphQL and returns
per-entity payloads suitable for the context_aggregation pipeline.
"""

import asyncio
from html import escape
import logging
from typing import Any

import httpx

from framework.database.connection import get_current_tenant
from framework.exceptions import ToolError
from framework.prompts.utils import xml_attr
from framework.security.redaction import redact_text
from framework.services.slack_integration_service import (
    SlackInstallationNotFoundError,
    SlackIntegrationError,
    get_slack_integration_service,
)
from framework.utils.graphql_helper import execute_graphql
from tools.slack.queries import (
    SLACK_CHANNEL_HISTORY_QUERY,
    SLACK_CHANNELS_QUERY,
    SLACK_USERS_QUERY,
)

logger = logging.getLogger(__name__)

CONTEXT_HISTORY_LIMIT = 20
MAX_CONTEXT_CHANNELS = 8
MAX_CONTEXT_USERS = 20
MAX_CONTEXT_FILES = 20
SLACK_WEB_API_BASE_URL = "https://slack.com/api"
DIRECT_SLACK_CONTEXT_ERRORS = (httpx.HTTPError, RuntimeError, TypeError, ValueError)


def _xml_text(value: Any) -> str:
    return escape(str(value or ""), quote=False)


def _log_direct_slack_context_skip(entry_type: str, entry_id: str, exc: BaseException) -> None:
    logger.warning(f"Skipping direct Slack {entry_type or 'entity'} context {entry_id}: {redact_text(str(exc))}")


def _workspace_metadata_fields(value: Any) -> dict[str, Any]:
    # Slack mention metadata is canonical snake_case at this boundary.
    if not isinstance(value, dict):
        return {}
    fields: dict[str, Any] = {}
    for key in ("team_id", "workspace_name", "workspace_domain"):
        metadata_value = value.get(key)
        if isinstance(metadata_value, str) and metadata_value:
            fields[key] = metadata_value
    return fields


def _display_name(profile: dict[str, Any]) -> str:
    """Canonical Slack display-name precedence. The profile is the only source."""
    return profile.get("display_name") or profile.get("real_name") or profile.get("name") or ""


async def _fetch_users_by_id(user_ids: set[str]) -> dict[str, dict[str, Any]]:
    """Resolve Slack user IDs to live profiles in one batched call.

    Deactivated users are dropped: a deleted account has no current name, and
    echoing the caller's stale label would be worse than omitting the entity.
    """
    if not user_ids:
        return {}
    ids = sorted(user_ids)
    try:
        data = await execute_graphql(
            "SlackUsers",
            SLACK_USERS_QUERY,
            {"userIds": ids, "limit": len(ids)},
            tool_name="slack_context_service",
        )
        users = data.get("slackUsers")
        if not isinstance(users, list):
            raise TypeError("SlackUsers response is malformed")
    except (ToolError, ValueError, TypeError, RuntimeError) as exc:
        logger.warning(f"Failed to resolve {len(ids)} Slack user profiles: {exc}")
        return {}

    return {
        user["id"]: user for user in users if isinstance(user, dict) and user.get("id") and not user.get("is_deleted")
    }


async def _fetch_conversations() -> dict[str, dict[str, Any]]:
    """Fetch the workspace conversation list as a {conversation_id: conversation} map.

    This is the only source of a channel's current name — history alone cannot
    tell us what the channel is called today.
    """
    try:
        data = await execute_graphql(
            "SlackConversations",
            SLACK_CHANNELS_QUERY,
            {"includeDirectMessages": True},
            tool_name="slack_context_service",
        )
        conversations = data.get("slackConversations")
        if not isinstance(conversations, list):
            raise TypeError("SlackConversations response is malformed")
    except (ToolError, ValueError, TypeError, RuntimeError) as exc:
        logger.warning(f"Failed to fetch Slack conversations: {exc}")
        return {}

    return {c["id"]: c for c in conversations if isinstance(c, dict) and c.get("id")}


async def _fetch_channel_messages(channel_id: str) -> list[dict[str, Any]] | None:
    """Fetch recent messages for one channel/DM. ``None`` means the fetch failed."""
    try:
        data = await execute_graphql(
            "SlackChannelHistory",
            SLACK_CHANNEL_HISTORY_QUERY,
            {"channel": channel_id, "limit": CONTEXT_HISTORY_LIMIT},
            tool_name="slack_context_service",
        )
        history = data.get("slackChannelHistory")
        if not isinstance(history, dict):
            raise TypeError("SlackChannelHistory response is malformed")
        messages = history.get("messages")
        if not isinstance(messages, list):
            raise TypeError("SlackChannelHistory.messages response is malformed")
        return [msg for msg in messages if isinstance(msg, dict)]
    except (ToolError, ValueError, TypeError, RuntimeError) as exc:
        logger.warning(f"Failed to fetch Slack channel history for {channel_id}: {exc}")
        return None


def _message_author_ids(messages: list[dict[str, Any]]) -> set[str]:
    return {msg["user"] for msg in messages if isinstance(msg.get("user"), str) and msg["user"]}


def _format_channel_entity(
    conversation: dict[str, Any],
    messages: list[dict[str, Any]],
    users_by_id: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """Format a channel/DM into an entity payload. Name comes from the conversation."""
    channel_id = conversation["id"]
    name = conversation.get("name") or channel_id

    if not messages:
        return {
            "system": "slack",
            "type": "channel",
            "ref_id": channel_id,
            "id": channel_id,
            "name": name,
            "content": f"Slack channel #{_xml_text(name)} ({_xml_text(channel_id)}) — no recent messages.",
        }

    lines = [f'<slack_channel id="{xml_attr(channel_id)}" name="{xml_attr(name)}">']
    for msg in messages:
        text = msg.get("text", "")
        if not text:
            continue
        author_id = msg.get("user")
        profile = users_by_id.get(author_id) if isinstance(author_id, str) else None
        author = _display_name(profile) if profile else "unknown"
        lines.append(f"[{_xml_text(author)}]: {_xml_text(text)}")
    lines.append("</slack_channel>")

    return {
        "system": "slack",
        "type": "channel",
        "ref_id": channel_id,
        "id": channel_id,
        "name": name,
        "content": "\n".join(lines),
    }


def _format_user_entity(profile: dict[str, Any]) -> dict[str, Any]:
    """Format a user profile dict into an entity payload. Name comes from the profile."""
    user_id = profile["id"]
    name = _display_name(profile) or user_id
    lines = [f'<slack_user id="{xml_attr(user_id)}" name="{xml_attr(name)}">']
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
        "ref_id": user_id,
        "id": user_id,
        "name": name,
        **_workspace_metadata_fields(profile),
        "content": "\n".join(lines),
    }


def _format_file_entity(file_id: str, metadata: dict[str, Any], file_info: dict[str, Any]) -> dict[str, Any]:
    """Format Slack file metadata without exposing private Slack URLs."""
    info = file_info
    title = info.get("title") or info.get("name") or file_id
    lines = [f'<slack_file id="{xml_attr(file_id)}" name="{xml_attr(title)}">']
    for label, key in (
        ("Title", "title"),
        ("Filename", "name"),
        ("Type", "pretty_type"),
        ("MIME type", "mimetype"),
        ("Size bytes", "size"),
        ("User", "user"),
    ):
        value = info.get(key)
        if value is not None and not isinstance(value, (dict, list)):
            lines.append(f"- {label}: {_xml_text(value)}")
    if not info:
        team_id = metadata.get("team_id")
        if team_id:
            lines.append(f"- Team: {_xml_text(team_id)}")
    lines.append("</slack_file>")

    return {
        "system": "slack",
        "type": "file",
        "ref_id": file_id,
        "id": file_id,
        "name": str(title),
        **_workspace_metadata_fields(metadata),
        "content": "\n".join(lines),
    }


def _entry_conversation_id(entry: dict[str, Any]) -> str:
    metadata = entry.get("metadata")
    if not isinstance(metadata, dict):
        return ""
    value = metadata.get("conversation_id")
    if isinstance(value, str) and value and value == value.strip():
        return value
    return ""


def _entry_team_id(entry: dict[str, Any]) -> str:
    metadata = entry.get("metadata")
    if not isinstance(metadata, dict):
        return ""
    value = metadata.get("team_id")
    if isinstance(value, str) and value and value == value.strip():
        return value
    return ""


async def _direct_slack_api_get(
    client: httpx.AsyncClient,
    *,
    bot_token: str,
    method: str,
    params: dict[str, Any],
) -> dict[str, Any]:
    response = await client.get(
        f"{SLACK_WEB_API_BASE_URL}/{method}",
        headers={"Authorization": f"Bearer {bot_token}"},
        params=params,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise TypeError(f"Slack {method} response is malformed")
    if payload.get("ok") is False:
        raise RuntimeError(str(payload.get("error") or f"Slack {method} failed"))
    return payload


def _profile_from_slack_user_payload(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Map a ``users.info`` payload to a profile. Deactivated users resolve to ``None``."""
    user = payload.get("user")
    if not isinstance(user, dict) or user.get("deleted"):
        return None
    profile_value = user.get("profile")
    profile = profile_value if isinstance(profile_value, dict) else {}
    return {
        "id": user.get("id"),
        "name": user.get("name"),
        "display_name": profile.get("display_name") or user.get("name"),
        "real_name": profile.get("real_name") or user.get("real_name"),
        "email": profile.get("email"),
    }


async def _direct_fetch_user_profile(
    client: httpx.AsyncClient,
    *,
    bot_token: str,
    user_id: str,
) -> dict[str, Any] | None:
    payload = await _direct_slack_api_get(
        client,
        bot_token=bot_token,
        method="users.info",
        params={"user": user_id},
    )
    return _profile_from_slack_user_payload(payload)


async def _direct_fetch_channel_name(
    client: httpx.AsyncClient,
    *,
    bot_token: str,
    channel_id: str,
) -> str:
    """Resolve a conversation's current name. DMs are named by their counterpart."""
    payload = await _direct_slack_api_get(
        client,
        bot_token=bot_token,
        method="conversations.info",
        params={"channel": channel_id},
    )
    channel = payload.get("channel")
    if not isinstance(channel, dict):
        raise TypeError("Slack conversations.info response is malformed")
    if channel.get("name"):
        return str(channel["name"])

    counterpart_id = channel.get("user")
    if isinstance(counterpart_id, str) and counterpart_id:
        profile = await _direct_fetch_user_profile(client, bot_token=bot_token, user_id=counterpart_id)
        if profile:
            return _display_name(profile) or channel_id
    return channel_id


async def _direct_fetch_channel_context(
    client: httpx.AsyncClient,
    *,
    bot_token: str,
    channel_id: str,
    metadata: dict[str, Any],
    user_cache: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
    name = await _direct_fetch_channel_name(client, bot_token=bot_token, channel_id=channel_id)
    payload = await _direct_slack_api_get(
        client,
        bot_token=bot_token,
        method="conversations.history",
        params={"channel": channel_id, "limit": CONTEXT_HISTORY_LIMIT},
    )
    messages = payload.get("messages")
    if not isinstance(messages, list):
        raise TypeError("Slack conversations.history response is malformed")

    if not messages:
        return {
            "system": "slack",
            "type": "channel",
            "ref_id": channel_id,
            "id": channel_id,
            "name": name,
            **_workspace_metadata_fields(metadata),
            "content": f"Slack channel #{_xml_text(name)} ({_xml_text(channel_id)}) — no recent messages.",
        }

    lines = [f'<slack_channel id="{xml_attr(channel_id)}" name="{xml_attr(name)}">']
    for msg in messages:
        if not isinstance(msg, dict):
            continue
        user_id = msg.get("user")
        user_label = "unknown"
        if isinstance(user_id, str) and user_id:
            profile = user_cache.get(user_id)
            if profile is None:
                try:
                    profile = await _direct_fetch_user_profile(client, bot_token=bot_token, user_id=user_id) or {}
                except DIRECT_SLACK_CONTEXT_ERRORS as exc:
                    _log_direct_slack_context_skip("user", user_id, exc)
                    profile = {}
                user_cache[user_id] = profile
            user_label = _display_name(profile) or "unknown"
        text = msg.get("text", "")
        if text:
            lines.append(f"[{_xml_text(user_label)}]: {_xml_text(text)}")
    lines.append("</slack_channel>")

    return {
        "system": "slack",
        "type": "channel",
        "ref_id": channel_id,
        "id": channel_id,
        "name": name,
        **_workspace_metadata_fields(metadata),
        "content": "\n".join(lines),
    }


async def _direct_fetch_file_context(
    client: httpx.AsyncClient,
    *,
    bot_token: str,
    file_id: str,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    payload = await _direct_slack_api_get(
        client,
        bot_token=bot_token,
        method="files.info",
        params={"file": file_id},
    )
    file_info = payload.get("file")
    return _format_file_entity(file_id, metadata, file_info if isinstance(file_info, dict) else {})


async def _get_direct_slack_entity_contexts(context_ids: list[dict[str, Any]]) -> list[dict[str, Any]] | None:
    """Resolve standalone Slack refs through AgentFlow-owned Slack tokens.

    Returns ``None`` when the current request has no tenant or no Slack team
    metadata, allowing the legacy GraphQL-backed resolver path to handle older
    Syncly-origin refs unchanged.
    """
    tenant_id = get_current_tenant()
    if not tenant_id:
        return None

    team_ids = sorted({_entry_team_id(entry) for entry in context_ids if isinstance(entry, dict)})
    team_ids = [team_id for team_id in team_ids if team_id]
    if not team_ids:
        return None

    service = get_slack_integration_service()
    try:
        installation_tokens_by_team = await service.get_enabled_installation_tokens_by_team(
            tenant_id=tenant_id,
            slack_team_ids=team_ids,
        )
    except (SlackIntegrationError, SlackInstallationNotFoundError, RuntimeError, ValueError) as exc:
        logger.warning(f"Direct Slack context unavailable for tenant {tenant_id}: {redact_text(str(exc))}")
        return None

    token_by_team = {team_id: tokens.bot_token for team_id, tokens in installation_tokens_by_team.items()}
    entities: list[dict[str, Any]] = []
    seen_channel_ids: set[tuple[str, str]] = set()
    seen_user_ids: set[tuple[str, str]] = set()
    seen_file_ids: set[tuple[str, str]] = set()
    user_cache_by_team: dict[str, dict[str, dict[str, Any]]] = {team_id: {} for team_id in token_by_team}

    async with httpx.AsyncClient(timeout=10) as client:
        for entry in context_ids:
            if not isinstance(entry, dict):
                continue
            team_id = _entry_team_id(entry)
            if not team_id:
                continue
            bot_token = token_by_team.get(team_id)
            user_cache = user_cache_by_team.get(team_id)
            if not bot_token or user_cache is None:
                continue
            entry_type = str(entry.get("ref_type") or "")
            entry_id = str(entry.get("ref_id") or "")
            metadata_value = entry.get("metadata")
            metadata: dict[str, Any] = metadata_value if isinstance(metadata_value, dict) else {}
            if not entry_id:
                continue

            if entry_type == "user":
                key = (team_id, entry_id)
                if key in seen_user_ids or len(seen_user_ids) >= MAX_CONTEXT_USERS:
                    continue
                seen_user_ids.add(key)
                try:
                    profile = await _direct_fetch_user_profile(client, bot_token=bot_token, user_id=entry_id)
                except DIRECT_SLACK_CONTEXT_ERRORS as exc:
                    _log_direct_slack_context_skip(entry_type, entry_id, exc)
                    continue
                if not profile:
                    logger.info(f"Skipping Slack user context {entry_id}: no live profile (missing or deactivated)")
                    continue
                profile_with_metadata = {**metadata, **profile}
                user_cache[entry_id] = profile_with_metadata
                entities.append(_format_user_entity(profile_with_metadata))
                continue

            if entry_type == "file":
                key = (team_id, entry_id)
                if key in seen_file_ids or len(seen_file_ids) >= MAX_CONTEXT_FILES:
                    continue
                seen_file_ids.add(key)
                try:
                    entities.append(
                        await _direct_fetch_file_context(
                            client,
                            bot_token=bot_token,
                            file_id=entry_id,
                            metadata=metadata,
                        )
                    )
                except DIRECT_SLACK_CONTEXT_ERRORS as exc:
                    _log_direct_slack_context_skip(entry_type, entry_id, exc)
                continue

            key = (team_id, entry_id)
            if key in seen_channel_ids or len(seen_channel_ids) >= MAX_CONTEXT_CHANNELS:
                continue
            seen_channel_ids.add(key)
            try:
                context = await _direct_fetch_channel_context(
                    client,
                    bot_token=bot_token,
                    channel_id=entry_id,
                    metadata=metadata,
                    user_cache=user_cache,
                )
            except DIRECT_SLACK_CONTEXT_ERRORS as exc:
                _log_direct_slack_context_skip(entry_type, entry_id, exc)
                continue
            if context:
                entities.append(context)

    return entities


def _capped(ids: list[str], cap: int, kind: str) -> list[str]:
    """Dedupe preserving order, then cap. Logs what the cap dropped."""
    unique = list(dict.fromkeys(ids))
    if len(unique) <= cap:
        return unique
    logger.info(f"Capped {kind} context refs at {cap}; dropped {len(unique) - cap}")
    return unique[:cap]


async def get_slack_entity_contexts(
    context_ids: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """
    Fetch Slack context as per-entity payloads suitable for context aggregation.

    Each entry in context_ids carries canonical context ref keys: ref_type,
    ref_id, and optional metadata. Names are always resolved from Slack by ID —
    a ref's ``label`` is never read — so renamed channels and users resolve to
    their current names, and deleted ones resolve to nothing rather than to a
    stale name.

    Returns a list of dicts:
      { system: "slack", type: "...", id: "...", name: "...", content: "..." }
    """
    if not context_ids:
        return []

    direct_contexts = await _get_direct_slack_entity_contexts(context_ids)
    if direct_contexts is not None:
        return direct_contexts

    raw_channel_ids: list[str] = []
    raw_user_ids: list[str] = []
    file_ref_count = 0

    for entry in context_ids:
        if not isinstance(entry, dict):
            continue
        entry_type = entry.get("ref_type", "")
        entry_id = entry.get("ref_id", "")
        if not entry_id:
            continue
        if entry_type == "user":
            raw_user_ids.append(entry_id)
            conversation_id = _entry_conversation_id(entry)
            if conversation_id:
                raw_channel_ids.append(conversation_id)
        elif entry_type == "file":
            file_ref_count += 1
        else:
            raw_channel_ids.append(entry_id)

    if file_ref_count:
        # Slack files are only readable through workspace-scoped tokens, which
        # is the direct path above. Syncly-origin refs cannot resolve them.
        logger.info(f"Skipping {file_ref_count} Slack file refs: no workspace token for this request")

    channel_ids = _capped(raw_channel_ids, MAX_CONTEXT_CHANNELS, "Slack channel")
    user_ids = _capped(raw_user_ids, MAX_CONTEXT_USERS, "Slack user")

    # Wave 1: conversation list (the only source of current channel names) plus
    # each channel's history, concurrently.
    conversations: dict[str, dict[str, Any]] = {}
    messages_by_channel: dict[str, list[dict[str, Any]] | None] = {}
    if channel_ids:
        conversations_task = asyncio.create_task(_fetch_conversations())
        histories = await asyncio.gather(*(_fetch_channel_messages(channel_id) for channel_id in channel_ids))
        conversations = await conversations_task
        messages_by_channel = dict(zip(channel_ids, histories, strict=True))

    # Wave 2: one batched profile lookup covering mentioned users and every
    # message author across all histories.
    author_ids = {
        author_id
        for messages in messages_by_channel.values()
        if messages
        for author_id in _message_author_ids(messages)
    }
    users_by_id = await _fetch_users_by_id(set(user_ids) | author_ids)

    entities: list[dict[str, Any]] = []
    for channel_id in channel_ids:
        conversation = conversations.get(channel_id)
        if conversation is None:
            logger.info(f"Skipping Slack channel context {channel_id}: not visible to this integration")
            continue
        messages = messages_by_channel.get(channel_id)
        if messages is None:
            continue
        entities.append(_format_channel_entity(conversation, messages, users_by_id))

    for user_id in user_ids:
        profile = users_by_id.get(user_id)
        if profile is None:
            logger.info(f"Skipping Slack user context {user_id}: no live profile (missing or deactivated)")
            continue
        entities.append(_format_user_entity(profile))

    return entities


async def resolve_slack_identity(ref_id: str, *, is_user: bool) -> str:
    """Resolve one Slack conversation or user id to its current name.

    Identity only — no history, no profile detail. ``""`` means the entity no
    longer exists or is not visible to this workspace's integration.
    """
    if is_user:
        profile = (await _fetch_users_by_id({ref_id})).get(ref_id)
        return _display_name(profile) if profile else ""
    conversation = (await _fetch_conversations()).get(ref_id)
    return str(conversation.get("name") or "") if conversation else ""
