"""Tenant-aware Slack turn handler wiring Socket Mode to AgentFlow runtime."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx

from app.slack_runtime import AgentFlowSlackRuntimeService
from config.settings import settings
from framework.services.agent_chat_runtime import resolve_agent_db_id_by_name_or_id
from framework.services.conversation_service import ConversationService
from framework.services.slack_integration_service import (
    SlackIntegrationService,
    get_slack_integration_service,
)
from framework.slack.agent_bridge import SlackAgentBridge
from framework.slack.events import SlackTurn
from framework.slack.file_ingest import SlackFileIngestError, ingest_slack_file
from framework.slack.stream_sink import post_slack_message

UNMAPPED_SLACK_USER_MESSAGE = (
    "I can see this Slack message, but your Slack user is not linked to an AgentFlow user yet. "
    "Ask an AgentFlow tenant admin to link your Slack profile by email."
)
SLACK_THREAD_GRANT_SOURCE = "slack_thread"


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
        binding = await self._integration_service.get_thread_binding(
            tenant_id=self._tenant_id,
            slack_team_id=turn.team_id,
            slack_channel_id=turn.channel_id,
            slack_thread_ts=turn.thread_ts,
        )
        conversation_id = str(binding.conversation_id) if binding is not None else None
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
        if binding is None and runtime.last_conversation_id:
            await self._integration_service.get_or_create_thread_binding(
                tenant_id=self._tenant_id,
                slack_team_id=turn.team_id,
                slack_channel_id=turn.channel_id,
                slack_thread_ts=turn.thread_ts,
                conversation_id=runtime.last_conversation_id,
                created_by_slack_user_id=turn.user_id,
                created_by_user_id=auth0_user_id,
                extra_metadata={"origin_id": turn.origin_id, "route": turn.route},
            )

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
    ) -> list[str] | None:
        if not turn.file_ids:
            return None
        agent_id = await resolve_agent_db_id_by_name_or_id(self._agent_ref)
        attachment_ids: list[str] = []
        async with httpx.AsyncClient(timeout=30) as session:
            for file_id in turn.file_ids:
                try:
                    result = await ingest_slack_file(
                        file_id,
                        agent_id=agent_id or self._agent_ref,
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
