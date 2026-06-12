"""Tenant-aware Slack turn handler wiring Socket Mode to AgentFlow runtime."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast, get_args

import httpx

from app.slack_runtime import AgentFlowSlackRuntimeService
from config.settings import settings
from framework.services.agent_chat_runtime import resolve_agent_db_id_by_name_or_id
from framework.services.conversation_service import ConversationService
from framework.services.slack_integration_service import (
    SlackIntegrationService,
    get_slack_integration_service,
)
from framework.slack.agent_bridge import SLACK_CONVERSATION_ORIGIN_TYPE, SlackAgentBridge
from framework.slack.events import SlackRoute, SlackTurn, slack_origin_id
from framework.slack.file_ingest import SlackFileIngestError, ingest_slack_file
from framework.slack.stream_sink import post_slack_message

UNMAPPED_SLACK_USER_MESSAGE = (
    "I can see this Slack message, but your Slack user is not linked to an AgentFlow user yet. "
    "Ask an AgentFlow tenant admin to link your Slack profile by email."
)
SLACK_THREAD_GRANT_SOURCE = "slack_thread"
_SLACK_ROUTES = frozenset(get_args(SlackRoute))
_SLACK_METADATA_STRING_MAX_LENGTH = 255


@dataclass(frozen=True)
class _ValidatedSlackOrigin:
    origin_id: str
    metadata: dict[str, Any]
    route: SlackRoute
    team_id: str
    channel_id: str
    thread_ts: str
    user_id: str | None


class SlackAgentTurnHandler:
    """Resolve Slack installation/user state, ingest files, and run SlackAgent."""

    def __init__(
        self,
        *,
        tenant_id: str,
        slack_client: Any,
        agent_ref: str | None = None,
        integration_service: SlackIntegrationService | None = None,
        slack_client_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self._tenant_id = tenant_id
        self._slack_client = slack_client
        self._slack_client_factory = slack_client_factory
        self._agent_ref = agent_ref or settings.SLACK_DEFAULT_AGENT_REF
        self._integration_service = integration_service or get_slack_integration_service()

    async def handle_turn(self, turn: SlackTurn) -> None:
        await self._integration_service.require_enabled_installation(
            tenant_id=self._tenant_id,
            slack_team_id=turn.team_id,
        )
        tokens = await self._integration_service.get_installation_tokens(
            tenant_id=self._tenant_id,
            slack_team_id=turn.team_id,
        )
        slack_client = self._client_for_token(tokens.bot_token)
        user_link = None
        if turn.user_id:
            user_link = await self._integration_service.find_user_link_by_slack_user(
                tenant_id=self._tenant_id,
                slack_team_id=turn.team_id,
                slack_user_id=turn.user_id,
            )
        if user_link is None:
            await post_slack_message(
                slack_client,
                channel_id=turn.channel_id,
                thread_ts=turn.thread_ts,
                text=UNMAPPED_SLACK_USER_MESSAGE,
            )
            return

        auth0_user_id = str(user_link.auth0_user_id)
        email = user_link.email if isinstance(user_link.email, str) else None
        display_name = user_link.display_name if isinstance(user_link.display_name, str) else None
        if not turn.text and not turn.file_ids:
            return

        binding = await self._integration_service.get_thread_binding(
            tenant_id=self._tenant_id,
            slack_team_id=turn.team_id,
            slack_channel_id=turn.channel_id,
            slack_thread_ts=turn.thread_ts,
        )
        conversation_id = str(binding.conversation_id) if binding is not None else None
        agent_id: str | None = None
        if binding is None or turn.file_ids:
            agent_id = await resolve_agent_db_id_by_name_or_id(self._agent_ref) or self._agent_ref
        if binding is None:
            conversation_id = await self._claim_thread_conversation(
                turn,
                auth0_user_id=auth0_user_id,
                agent_id=agent_id or self._agent_ref,
            )
        if conversation_id is not None:
            await ConversationService.upsert_grant(
                conversation_id=conversation_id,
                grantee_type="user",
                grantee_id=auth0_user_id,
                access_level="editor",
                grant_source=SLACK_THREAD_GRANT_SOURCE,
                granted_by_user_id=auth0_user_id,
            )

        try:
            attachment_ids = await self._ingest_files(
                turn,
                auth0_user_id=auth0_user_id,
                bot_token=tokens.bot_token,
                slack_client=slack_client,
                conversation_id=conversation_id,
                agent_id=agent_id,
            )
        except SlackFileIngestError as exc:
            await post_slack_message(
                slack_client,
                channel_id=turn.channel_id,
                thread_ts=turn.thread_ts,
                text=f"I could not read the Slack file for this request: {exc}",
            )
            return
        runtime = AgentFlowSlackRuntimeService(
            tenant_id=self._tenant_id,
            auth0_user_id=auth0_user_id,
            email=email,
            name=display_name,
        )
        await SlackAgentBridge(
            runtime_service=runtime,
            slack_client=slack_client,
            agent_ref=self._agent_ref,
        ).handle_turn(turn, attachment_ids=attachment_ids, conversation_id=conversation_id)

    def _client_for_token(self, bot_token: str) -> Any:
        if self._slack_client_factory is not None:
            return self._slack_client_factory(bot_token)
        return self._slack_client

    async def _ingest_files(
        self,
        turn: SlackTurn,
        *,
        auth0_user_id: str,
        bot_token: str,
        slack_client: Any,
        conversation_id: str | None,
        agent_id: str | None = None,
    ) -> list[str] | None:
        if not turn.file_ids:
            return None
        resolved_agent_id = agent_id or await resolve_agent_db_id_by_name_or_id(self._agent_ref) or self._agent_ref
        attachment_ids: list[str] = []
        async with httpx.AsyncClient(timeout=30) as session:
            for file_id in turn.file_ids:
                try:
                    result = await ingest_slack_file(
                        file_id,
                        agent_id=resolved_agent_id,
                        conversation_id=conversation_id,
                        tenant=self._tenant_id,
                        uploaded_by_user_id=auth0_user_id,
                        client=slack_client,
                        session=session,
                        bearer_token=bot_token,
                        max_size_bytes=settings.SLACK_FILE_MAX_BYTES,
                    )
                except SlackFileIngestError:
                    raise
                attachment_id = result.get("id") or result.get("attachment_id")
                if isinstance(attachment_id, str) and attachment_id:
                    attachment_ids.append(attachment_id)
        return attachment_ids or None

    async def _claim_thread_conversation(self, turn: SlackTurn, *, auth0_user_id: str, agent_id: str) -> str:
        origin = _validated_slack_origin(turn)
        conversation, _ = await ConversationService.get_or_create_conversation_by_origin(
            owner_user_id=auth0_user_id,
            origin_type=SLACK_CONVERSATION_ORIGIN_TYPE,
            origin_id=origin.origin_id,
            title=f"Slack {origin.channel_id}",
            agent_id=agent_id,
            origin_metadata=origin.metadata,
            context_refs=[dict(ref) for ref in turn.context_refs] or None,
        )
        binding, _ = await self._integration_service.get_or_create_thread_binding(
            tenant_id=self._tenant_id,
            slack_team_id=origin.team_id,
            slack_channel_id=origin.channel_id,
            slack_thread_ts=origin.thread_ts,
            conversation_id=conversation.id,
            created_by_slack_user_id=origin.user_id,
            created_by_user_id=auth0_user_id,
            extra_metadata={"origin_id": origin.origin_id, "route": origin.route},
        )
        return str(binding.conversation_id)


def _validated_slack_origin(turn: SlackTurn) -> _ValidatedSlackOrigin:
    turn_metadata = turn.origin_metadata if isinstance(turn.origin_metadata, dict) else {}
    route = _validated_slack_route(turn.route)
    team_id = _validated_slack_metadata_string(turn.team_id, "team_id")
    channel_id = _validated_slack_metadata_string(turn.channel_id, "channel_id")
    thread_ts = _validated_slack_metadata_string(turn.thread_ts, "thread_ts")
    message_ts = _validated_slack_metadata_string(turn.message_ts, "message_ts")
    event_ts = _validated_slack_metadata_string(turn.event_ts, "event_ts")
    enterprise_id = _validated_slack_metadata_string(turn.enterprise_id, "enterprise_id", required=False)
    channel_type = _validated_slack_channel_type(route, channel_id, turn_metadata.get("channel_type"))
    event_id = _validated_slack_metadata_string(turn.event_id, "event_id", required=False)
    user_id = _validated_slack_metadata_string(turn.user_id, "user_id", required=False)
    bot_id = _validated_slack_metadata_string(turn.bot_id, "bot_id", required=False)
    file_ids = [_validated_slack_metadata_string(file_id, "file_ids[]") for file_id in turn.file_ids]
    origin_id = slack_origin_id(team_id=team_id, channel_id=channel_id, thread_ts=thread_ts)
    if turn.origin_id != origin_id:
        raise ValueError("Slack turn origin_id does not match normalized team, channel, and thread identifiers")

    metadata: dict[str, Any] = {
        "source": "slack",
        "route": route,
        "team_id": team_id,
        "enterprise_id": enterprise_id,
        "channel_id": channel_id,
        "channel_type": channel_type,
        "thread_ts": thread_ts,
        "message_ts": message_ts,
        "event_ts": event_ts,
        "event_id": event_id,
        "user_id": user_id,
        "bot_id": bot_id,
        "file_ids": file_ids or None,
    }
    return _ValidatedSlackOrigin(
        origin_id=origin_id,
        metadata={key: value for key, value in metadata.items() if value is not None},
        route=route,
        team_id=team_id,
        channel_id=channel_id,
        thread_ts=thread_ts,
        user_id=user_id,
    )


def _validated_slack_channel_type(route: SlackRoute, channel_id: str, raw_channel_type: Any) -> str:
    if route == "message.im" or channel_id.startswith("D"):
        return "direct_message"
    if channel_id.startswith("G"):
        return "private_channel"
    if channel_id.startswith("C"):
        return "public_channel"

    channel_type = _validated_slack_metadata_string(
        raw_channel_type,
        "origin_metadata.channel_type",
        required=False,
    )
    if channel_type in {None, "channel"}:
        return "channel"
    raise ValueError("Slack turn origin_metadata.channel_type is not supported")


def _validated_slack_route(route: str) -> SlackRoute:
    if route not in _SLACK_ROUTES:
        raise ValueError("Slack turn route is not supported")
    return cast(SlackRoute, route)


def _validated_slack_metadata_string(value: Any, field_name: str, *, required: bool = True) -> str | None:
    if value is None:
        if required:
            raise ValueError(f"Slack turn {field_name} is required")
        return None
    if not isinstance(value, str) or not value:
        raise ValueError(f"Slack turn {field_name} must be a non-empty string")
    if value != value.strip() or any(ord(char) < 32 for char in value):
        raise ValueError(f"Slack turn {field_name} cannot include padding or control characters")
    if len(value) > _SLACK_METADATA_STRING_MAX_LENGTH:
        raise ValueError(f"Slack turn {field_name} cannot exceed {_SLACK_METADATA_STRING_MAX_LENGTH} characters")
    return value
