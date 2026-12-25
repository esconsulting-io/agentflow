"""Slack thread entity resolver: the Slack thread a Slack turn runs in, read with the installation's bot token.

Startup registers ``resolve_slack_thread_entities`` for the ``slack_thread`` ref system.

A Slack turn attaches one ``slack_thread`` ref naming its own thread (``framework.slack.events``). The thread is read
only for a participant of that Slack conversation, in that conversation's own run, so a ref sent from any other
chat cannot read a thread through the bot. A ref is read when all of these hold:

- a live Slack thread binding exists for the current tenant, the ref's workspace, channel and thread timestamp, and
  binds it to the conversation this run belongs to;
- the requesting principal owns that conversation or holds its Slack thread participant grant.

Any other ref resolves as ``unavailable`` without a Slack call. Reading needs the bot's ``*:history`` scope for the
channel and ``users:read``; a bot without them resolves the ref as ``unavailable``.

An authorized thread resolves to the parent message plus the most recent replies, with author names from
``users.info``. The content is JSON labelled ``content_trust: untrusted_external``; the turn-context renderer escapes
it inside its ``resolved_mention`` block and marks it as externally supplied data.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
import json
from typing import Any
import uuid

from slack_sdk.web.async_client import AsyncWebClient
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.context.entity_resolvers import EntityResolverResult, UnresolvedContextRef, build_unresolved_ref
from agentflow_core.context.tool_context import get_conversation_id, get_user_id
from agentflow_core.database.connection import get_current_tenant, tenant_session_scope
from agentflow_core.database.migration_models import Conversation, ConversationGrant, SlackThreadBinding
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.slack.events import (
    SLACK_THREAD_GRANT_SOURCE,
    SLACK_THREAD_REF_SYSTEM,
    SLACK_THREAD_REF_TYPE,
    SlackThreadRef,
    parse_slack_thread_ref_id,
)
from agentflow_core.slack.slack_integration_service import SlackIntegrationError, get_slack_integration_service
from agentflow_core.slack.stream_sink import SlackStreamError, SlackStreamUnsupported, _call_slack_api, _ensure_ok
from agentflow_core.tools.content_trust import UNTRUSTED_EXTERNAL
from agentflow_core.utils.async_tasks import bounded_gather

logger = get_logger()

THREAD_CONTEXT_MESSAGE_LIMIT = 20
THREAD_REPLIES_PAGE_SIZE = 200
THREAD_REPLIES_MAX_PAGES = 5
AUTHOR_LOOKUP_CONCURRENCY = 5


async def _authorized_bot_ids(
    threads: Sequence[SlackThreadRef], *, session: AsyncSession | None = None
) -> dict[SlackThreadRef, uuid.UUID]:
    """Return the bot bound to each thread the requester may read in the current run, in one query."""
    conversation_id = get_conversation_id()
    user_id = get_user_id()
    if conversation_id is None or user_id is None or not threads:
        return {}
    participant_grant = (
        sa.select(ConversationGrant.id)
        .where(
            ConversationGrant.conversation_id == SlackThreadBinding.conversation_id,
            ConversationGrant.grantee_type == "user",
            ConversationGrant.grantee_id == user_id,
            ConversationGrant.grant_source == SLACK_THREAD_GRANT_SOURCE,
            ConversationGrant.revoked_at.is_(None),
        )
        .exists()
    )
    query = (
        sa.select(
            SlackThreadBinding.slack_team_id,
            SlackThreadBinding.slack_channel_id,
            SlackThreadBinding.slack_thread_ts,
            SlackThreadBinding.bot_id,
        )
        .join(Conversation, Conversation.id == SlackThreadBinding.conversation_id)
        .where(
            SlackThreadBinding.conversation_id == conversation_id,
            SlackThreadBinding.archived_at.is_(None),
            sa.tuple_(
                SlackThreadBinding.slack_team_id,
                SlackThreadBinding.slack_channel_id,
                SlackThreadBinding.slack_thread_ts,
            ).in_([(thread.team_id, thread.channel_id, thread.thread_ts) for thread in threads]),
            sa.or_(Conversation.owner_user_id == user_id, participant_grant),
        )
    )
    async with tenant_session_scope(session) as scoped:
        rows = (await scoped.execute(query)).all()
    return {
        SlackThreadRef(team_id=row.slack_team_id, channel_id=row.slack_channel_id, thread_ts=row.slack_thread_ts): (
            row.bot_id
        )
        for row in rows
    }


async def _read_thread_messages(
    client: Any, thread: SlackThreadRef, *, exclude_ts: str | None
) -> tuple[list[Mapping[str, Any]], int, bool]:
    """Return the parent plus the most recent replies, the number of replies left out, and whether paging stopped.

    ``exclude_ts`` is the message the turn itself carries, which the model already has as the user message.
    """
    parent: Mapping[str, Any] | None = None
    replies: deque[Mapping[str, Any]] = deque(maxlen=THREAD_CONTEXT_MESSAGE_LIMIT - 1)
    reply_count = 0
    cursor: str | None = None
    for _ in range(THREAD_REPLIES_MAX_PAGES):
        params: dict[str, Any] = {
            "channel": thread.channel_id,
            "ts": thread.thread_ts,
            "limit": THREAD_REPLIES_PAGE_SIZE,
        }
        if cursor is not None:
            params["cursor"] = cursor
        page = _ensure_ok(await _call_slack_api(client, "conversations.replies", **params))
        for message in page["messages"]:
            if message["ts"] == exclude_ts:
                continue
            if message["ts"] == thread.thread_ts:
                parent = message
                continue
            replies.append(message)
            reply_count += 1
        cursor = page.get("response_metadata", {}).get("next_cursor") if page.get("has_more") else None
        if not cursor:
            break
    messages = [*([parent] if parent is not None else []), *replies]
    return messages, reply_count - len(replies), cursor is not None


async def _author_names(client: Any, user_ids: list[str]) -> dict[str, str]:
    async def lookup(user_id: str) -> tuple[str, str | None]:
        try:
            payload = _ensure_ok(await _call_slack_api(client, "users.info", user=user_id))
        except SlackStreamError as exc:
            # The SDK raises "<method>: <error>"; an ``ok: false`` mapping raises the bare error code.
            if str(exc).rsplit(": ", 1)[-1] == "user_not_found":
                return user_id, None
            raise
        user = payload["user"]
        name = (
            user.get("profile", {}).get("display_name") or user.get("profile", {}).get("real_name") or user.get("name")
        )
        return user_id, name if isinstance(name, str) and name else None

    results = await bounded_gather(*(lookup(user_id) for user_id in user_ids), max_concurrent=AUTHOR_LOOKUP_CONCURRENCY)
    return {user_id: name for user_id, name in results if name is not None}


def _message_context(message: Mapping[str, Any], names: Mapping[str, str]) -> dict[str, Any]:
    ts = message["ts"]
    context: dict[str, Any] = {"ts": ts, "time": datetime.fromtimestamp(float(ts), UTC).isoformat()}
    if message.get("bot_id"):
        context["author_type"] = "bot"
        context["author"] = message.get("bot_profile", {}).get("name") or message.get("username") or message["bot_id"]
    elif message.get("user"):
        context["author_type"] = "user"
        context["author_id"] = message["user"]
        if message["user"] in names:
            context["author"] = names[message["user"]]
    context["text"] = message.get("text", "")
    files = [file["name"] for file in message.get("files", []) if file.get("name")]
    if files:
        context["files"] = files
    return context


async def _thread_entity(ref: dict[str, Any], thread: SlackThreadRef, bot_token: str) -> dict[str, Any]:
    client = AsyncWebClient(token=bot_token, retry_handlers=[])
    metadata = ref.get("metadata")
    trigger_ts = metadata.get("message_ts") if isinstance(metadata, dict) else None
    messages, omitted, paging_stopped = await _read_thread_messages(client, thread, exclude_ts=trigger_ts)
    human_authors = list(
        dict.fromkeys(message["user"] for message in messages if not message.get("bot_id") and message.get("user"))
    )
    names = await _author_names(client, human_authors)
    document: dict[str, Any] = {
        "content_trust": UNTRUSTED_EXTERNAL,
        "slack_thread": {"team_id": thread.team_id, "channel_id": thread.channel_id, "thread_ts": thread.thread_ts},
        "messages": [_message_context(message, names) for message in messages],
    }
    if omitted:
        document["omitted_earlier_replies"] = omitted
    if paging_stopped:
        document["newer_replies_not_read"] = True
    return {
        "system": SLACK_THREAD_REF_SYSTEM,
        "type": SLACK_THREAD_REF_TYPE,
        "ref_id": ref["ref_id"],
        "id": thread.ref_id,
        "name": "Slack thread",
        "content": json.dumps(document, ensure_ascii=False),
    }


async def resolve_slack_thread_entities(refs: list[dict[str, Any]]) -> EntityResolverResult:
    """Resolve ``slack_thread`` refs the requester may read in this run; every other ref is ``unavailable``."""
    tenant_id = get_current_tenant()
    if tenant_id is None:
        raise RuntimeError("Slack thread context requires a tenant context")
    resolved: list[dict[str, Any] | UnresolvedContextRef] = []
    parsed: dict[int, SlackThreadRef] = {}
    for index, ref in enumerate(refs):
        if ref["ref_type"] != SLACK_THREAD_REF_TYPE:
            resolved.append(build_unresolved_ref(ref, reason="unavailable"))
            continue
        try:
            parsed[index] = parse_slack_thread_ref_id(ref["ref_id"])
        except ValueError:
            resolved.append(build_unresolved_ref(ref, reason="unavailable"))

    bot_ids = await _authorized_bot_ids(list(dict.fromkeys(parsed.values())))
    teams_by_bot: dict[uuid.UUID, set[str]] = {}
    for thread, bot_id in bot_ids.items():
        teams_by_bot.setdefault(bot_id, set()).add(thread.team_id)
    tokens: dict[tuple[uuid.UUID, str], str] = {}
    for bot_id, team_ids in teams_by_bot.items():
        try:
            bot_tokens = await get_slack_integration_service(bot_id).get_enabled_installation_tokens_by_team(
                tenant_id=tenant_id, slack_team_ids=team_ids
            )
        except SlackIntegrationError as exc:
            logger.info(
                f"Slack thread context skipped: {redact_text(str(exc))}",
                event="slack_thread_context.installation_unavailable",
                data={"bot_id": str(bot_id)},
            )
            continue
        tokens.update({(bot_id, team_id): team_tokens.bot_token for team_id, team_tokens in bot_tokens.items()})

    readable: list[tuple[dict[str, Any], SlackThreadRef, str]] = []
    for index, thread in parsed.items():
        bot_id = bot_ids.get(thread)
        token = tokens.get((bot_id, thread.team_id)) if bot_id is not None else None
        if token is None:
            resolved.append(build_unresolved_ref(refs[index], reason="unavailable"))
        else:
            readable.append((refs[index], thread, token))

    results = await bounded_gather(
        *(_thread_entity(ref, thread, token) for ref, thread, token in readable), return_exceptions=True
    )
    for (ref, thread, _), result in zip(readable, results, strict=True):
        if isinstance(result, BaseException):
            if not isinstance(result, Exception):
                raise result
            safe_error = redact_text(str(result))
            if isinstance(result, SlackStreamUnsupported):
                logger.info(
                    f"Slack thread context needs a bot scope this app lacks: {safe_error}",
                    event="slack_thread_context.scope_missing",
                    data={"team_id": thread.team_id, "channel_id": thread.channel_id, "error": safe_error},
                )
                resolved.append(build_unresolved_ref(ref, reason="unavailable"))
                continue
            logger.warning(
                f"Slack thread context could not be read: {safe_error}",
                event="slack_thread_context.read_failed",
                data={"team_id": thread.team_id, "channel_id": thread.channel_id, "error": safe_error},
            )
            resolved.append(build_unresolved_ref(ref, reason="error"))
        else:
            resolved.append(result)
    return resolved
