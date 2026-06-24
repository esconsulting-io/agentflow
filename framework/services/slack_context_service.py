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

logger = logging.getLogger(__name__)

CHANNEL_HISTORY_QUERY = """
query SlackChannelHistory($channel: String!, $limit: Int, $integrationUuid: ID) {
  slackChannelHistory(channel: $channel, limit: $limit, integrationUuid: $integrationUuid) {
    conversation_id
    integrationUuid
    teamId
    workspaceName
    workspaceDomain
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
    integrationUuid
    teamId
    workspaceName
    workspaceDomain
    name
    display_name
    real_name
    email
  }
}
"""

CONTEXT_HISTORY_LIMIT = 20
DIRECTORY_LIMIT = 500
MAX_CONTEXT_CHANNELS = 8
MAX_CONTEXT_USERS = 20
MAX_CONTEXT_FILES = 20
SLACK_WEB_API_BASE_URL = "https://slack.com/api"
DIRECT_SLACK_CONTEXT_ERRORS = (httpx.HTTPError, RuntimeError, TypeError, ValueError)


def _xml_text(value: Any) -> str:
    return escape(str(value or ""), quote=False)


def _log_direct_slack_context_skip(entry_type: str, entry_id: str, exc: BaseException) -> None:
    logger.warning(f"Skipping direct Slack {entry_type or 'entity'} context {entry_id}: {redact_text(str(exc))}")


def _workspace_fields_from_payload(value: dict[str, Any]) -> dict[str, Any]:
    return {
        key: item
        for key, item in {
            "integration_uuid": value.get("integrationUuid") or value.get("integration_uuid"),
            "team_id": value.get("teamId") or value.get("team_id"),
            "workspace_name": value.get("workspaceName") or value.get("workspace_name"),
            "workspace_domain": value.get("workspaceDomain") or value.get("workspace_domain"),
        }.items()
        if isinstance(item, str) and item
    }


def _payload_matches_integration_uuid(value: dict[str, Any], integration_uuid: str | None) -> bool:
    if not integration_uuid:
        return True
    return value.get("integrationUuid") == integration_uuid


async def _fetch_user_directory(integration_uuid: str | None = None) -> dict[str, dict[str, Any]]:
    """Fetch workspace user directory and return a {user_id: profile_dict} map."""
    try:
        variables: dict[str, Any] = {"limit": DIRECTORY_LIMIT}
        data = await execute_graphql(
            "SlackUsers",
            SLACK_USERS_QUERY,
            variables,
            tool_name="slack_context_service",
        )
        users = data.get("slackUsers", [])
        if not isinstance(users, list):
            raise TypeError("SlackUsers response is malformed")

        directory: dict[str, dict[str, Any]] = {}
        for u in users:
            if not isinstance(u, dict) or not u.get("id"):
                continue
            if not _payload_matches_integration_uuid(u, integration_uuid):
                continue
            directory[u["id"]] = u
        return directory
    except (ToolError, ValueError, TypeError, RuntimeError) as exc:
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
    integration_uuid: str | None = None,
) -> dict[str, Any] | None:
    """Fetch recent history for a channel/DM and format as an entity payload."""
    try:
        variables: dict[str, Any] = {"channel": channel_id, "limit": CONTEXT_HISTORY_LIMIT}
        if integration_uuid:
            variables["integrationUuid"] = integration_uuid
        data = await execute_graphql(
            "SlackChannelHistory",
            CHANNEL_HISTORY_QUERY,
            variables,
            tool_name="slack_context_service",
        )
        history = data.get("slackChannelHistory")
        if not isinstance(history, dict):
            raise TypeError("SlackChannelHistory response is malformed")
        messages = history.get("messages", [])
        if not isinstance(messages, list):
            raise TypeError("SlackChannelHistory.messages response is malformed")

        if not messages:
            return {
                "system": "slack",
                "type": "channel",
                "id": channel_id,
                "name": name,
                **_workspace_fields_from_payload(history),
                "content": f"Slack channel #{_xml_text(name)} ({_xml_text(channel_id)}) — no recent messages.",
            }

        lines = [f'<slack_channel id="{xml_attr(channel_id)}" name="{xml_attr(name)}">']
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
            **_workspace_fields_from_payload(history),
            "content": "\n".join(lines),
        }
    except (ToolError, ValueError, TypeError, RuntimeError) as exc:
        logger.warning(f"Failed to fetch Slack channel context for {channel_id}: {exc}")
        return None


def _format_user_entity(user_id: str, name: str, profile: dict[str, Any]) -> dict[str, Any]:
    """Format a user profile dict into an entity payload."""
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
        "id": user_id,
        "name": name,
        **_workspace_fields_from_payload(profile),
        "content": "\n".join(lines),
    }


def _format_file_entity(
    file_id: str, name: str, metadata: dict[str, Any], file_info: dict[str, Any] | None = None
) -> dict[str, Any]:
    """Format Slack file metadata without exposing private Slack URLs."""
    info = file_info or {}
    title = info.get("title") or info.get("name") or name or file_id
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
        "id": file_id,
        "name": str(title),
        **_workspace_fields_from_payload(metadata),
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


def _entry_integration_uuid(entry: dict[str, Any]) -> str:
    metadata = entry.get("metadata")
    if isinstance(metadata, dict):
        for key in ("integration_uuid", "integrationUuid"):
            value = metadata.get(key)
            if isinstance(value, str) and value and value == value.strip():
                return value
    for key in ("integration_uuid", "integrationUuid"):
        value = entry.get(key)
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
    user = payload.get("user")
    if not isinstance(user, dict):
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


async def _direct_fetch_channel_context(
    client: httpx.AsyncClient,
    *,
    bot_token: str,
    channel_id: str,
    name: str,
    user_cache: dict[str, dict[str, Any]],
) -> dict[str, Any] | None:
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
            "id": channel_id,
            "name": name,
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
            user_label = _resolve_display_name({user_id: profile}, user_id)
        text = msg.get("text", "")
        if text:
            lines.append(f"[{_xml_text(user_label)}]: {_xml_text(text)}")
    lines.append("</slack_channel>")

    return {
        "system": "slack",
        "type": "channel",
        "id": channel_id,
        "name": name,
        "content": "\n".join(lines),
    }


async def _direct_fetch_file_context(
    client: httpx.AsyncClient,
    *,
    bot_token: str,
    file_id: str,
    name: str,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    payload = await _direct_slack_api_get(
        client,
        bot_token=bot_token,
        method="files.info",
        params={"file": file_id},
    )
    file_info = payload.get("file") if isinstance(payload.get("file"), dict) else {}
    return _format_file_entity(file_id, name, metadata, file_info)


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

    token_by_team: dict[str, str] = {}
    service = get_slack_integration_service()
    try:
        for team_id in team_ids:
            token_by_team[team_id] = (
                await service.get_installation_tokens(tenant_id=tenant_id, slack_team_id=team_id)
            ).bot_token
    except (SlackIntegrationError, SlackInstallationNotFoundError, RuntimeError, ValueError) as exc:
        logger.warning(f"Direct Slack context unavailable for tenant {tenant_id}: {exc}")
        return None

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
            bot_token = token_by_team.get(team_id)
            if not bot_token:
                continue
            entry_type = str(entry.get("ref_type") or "")
            entry_id = str(entry.get("ref_id") or "")
            entry_name = str(entry.get("label") or entry_id)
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
                if profile:
                    user_cache_by_team[team_id][entry_id] = profile
                    entities.append(_format_user_entity(entry_id, entry_name, profile))
                else:
                    entities.append(
                        {
                            "system": "slack",
                            "type": "user",
                            "id": entry_id,
                            "name": entry_name,
                            "content": f"Slack user {_xml_text(entry_name)} ({_xml_text(entry_id)}).",
                        }
                    )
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
                            name=entry_name,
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
                    name=entry_name,
                    user_cache=user_cache_by_team[team_id],
                )
            except DIRECT_SLACK_CONTEXT_ERRORS as exc:
                _log_direct_slack_context_skip(entry_type, entry_id, exc)
                continue
            if context:
                entities.append(context)

    return entities


async def _fetch_user_context(user_id: str, name: str, integration_uuid: str | None = None) -> dict[str, Any] | None:
    """Fetch user profile info and format as an entity payload."""
    try:
        variables: dict[str, Any] = {"query": name, "limit": 5}
        data = await execute_graphql(
            "SlackUsers",
            SLACK_USERS_QUERY,
            variables,
            tool_name="slack_context_service",
        )
        users = data.get("slackUsers", [])
        if not isinstance(users, list):
            raise TypeError("SlackUsers response is malformed")

        matched = next(
            (
                u
                for u in users
                if isinstance(u, dict)
                and u.get("id") == user_id
                and _payload_matches_integration_uuid(u, integration_uuid)
            ),
            None,
        )
        if not matched:
            return {
                "system": "slack",
                "type": "user",
                "id": user_id,
                "name": name,
                "content": f"Slack user {_xml_text(name)} ({_xml_text(user_id)}).",
            }

        return _format_user_entity(user_id, name, matched)
    except (ToolError, ValueError, TypeError, RuntimeError) as exc:
        logger.warning(f"Failed to fetch Slack user context for {user_id}: {exc}")
        return None


async def get_slack_entity_contexts(
    context_ids: list[dict[str, Any]],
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

    direct_contexts = await _get_direct_slack_entity_contexts(context_ids)
    if direct_contexts is not None:
        return direct_contexts

    has_channels = any(
        isinstance(e, dict) and (e.get("ref_type") != "user" or bool(_entry_conversation_id(e))) for e in context_ids
    )

    channel_tasks = []
    directory_tasks: dict[str, asyncio.Task[dict[str, dict[str, Any]]]] = {}
    seen_channel_ids: set[tuple[str, str]] = set()
    user_entries = []
    file_entries = []
    skipped_channel_count = 0
    skipped_user_count = 0
    skipped_file_count = 0

    def get_directory_task(integration_uuid: str) -> asyncio.Task[dict[str, dict[str, Any]]]:
        if integration_uuid not in directory_tasks:
            directory_tasks[integration_uuid] = asyncio.create_task(_fetch_user_directory(integration_uuid or None))
        return directory_tasks[integration_uuid]

    async def fetch_channel_context_with_directory(
        channel_id: str,
        name: str,
        integration_uuid: str,
    ) -> dict[str, Any] | None:
        directory = await get_directory_task(integration_uuid) if has_channels else {}
        return await _fetch_channel_context(channel_id, name, directory, integration_uuid or None)

    def enqueue_channel_context(channel_id: str, name: str, integration_uuid: str) -> None:
        nonlocal skipped_channel_count
        key = (integration_uuid, channel_id)
        if key in seen_channel_ids:
            return
        if len(channel_tasks) >= MAX_CONTEXT_CHANNELS:
            skipped_channel_count += 1
            return
        seen_channel_ids.add(key)
        channel_tasks.append(fetch_channel_context_with_directory(channel_id, name, integration_uuid))

    for entry in context_ids:
        if not isinstance(entry, dict):
            continue
        entry_type = entry.get("ref_type", "")
        entry_id = entry.get("ref_id", "")
        entry_name = entry.get("label", "")
        integration_uuid = _entry_integration_uuid(entry)
        if not entry_id:
            continue

        if entry_type == "user":
            if len(user_entries) < MAX_CONTEXT_USERS:
                user_entries.append(entry)
            else:
                skipped_user_count += 1
            conversation_id = _entry_conversation_id(entry)
            if conversation_id:
                enqueue_channel_context(conversation_id, entry_name or entry_id, integration_uuid)
        elif entry_type == "file":
            if len(file_entries) < MAX_CONTEXT_FILES:
                file_entries.append(entry)
            else:
                skipped_file_count += 1
        else:
            enqueue_channel_context(entry_id, entry_name, integration_uuid)

    if skipped_channel_count:
        logger.info(
            f"Skipped {skipped_channel_count} Slack channel context fetches after reaching cap {MAX_CONTEXT_CHANNELS}"
        )
    if skipped_user_count:
        logger.info(f"Skipped {skipped_user_count} Slack user context fetches after reaching cap {MAX_CONTEXT_USERS}")
    if skipped_file_count:
        logger.info(f"Skipped {skipped_file_count} Slack file contexts after reaching cap {MAX_CONTEXT_FILES}")

    results = await asyncio.gather(*channel_tasks, return_exceptions=True)

    entities = []
    for result in results:
        if isinstance(result, dict):
            entities.append(result)
        elif isinstance(result, Exception):
            logger.warning(f"Slack context fetch task failed: {result}")

    for entry in user_entries:
        uid, uname = entry["ref_id"], entry.get("label", "")
        integration_uuid = _entry_integration_uuid(entry)
        directory = await get_directory_task(integration_uuid) if has_channels else {}
        profile = directory.get(uid)
        if profile:
            entities.append(_format_user_entity(uid, uname, profile))
        else:
            result = await _fetch_user_context(uid, uname, integration_uuid or None)
            if result:
                entities.append(result)

    for entry in file_entries:
        metadata = entry.get("metadata") if isinstance(entry.get("metadata"), dict) else {}
        entities.append(_format_file_entity(entry["ref_id"], entry.get("label", ""), metadata))

    return entities
