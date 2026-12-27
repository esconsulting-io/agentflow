"""Tenant-aware Slack turn handler wiring Socket Mode to AgentFlow runtime."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, Literal, Protocol, cast, get_args, overload

from slack_sdk.errors import SlackApiError

from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.defaults import artifact_server_managed_content_keys
from agentflow_core.artifacts.markers import iter_artifact_markers
from agentflow_core.attachment_policy import MAX_ATTACHMENT_FILE_COUNT, MAX_ATTACHMENT_FILE_SIZE_BYTES
from agentflow_core.attachments import collect_file_ids_from_artifact_content
from agentflow_core.channels.runtime import ChannelRuntimeService
from agentflow_core.chat_runs.agent_chat_runtime import resolve_agent_db_id_by_name_or_id
from agentflow_core.config.settings import settings as deployment_settings
from agentflow_core.conversation_management.conversation_service import ConversationService
from agentflow_core.database.migration_models import SlackBot, SlackThreadBinding
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text
from agentflow_core.slack.actions import (
    SlackActionContext,
    SlackMessageAction,
    get_slack_action_handler,
    get_slack_view_opener,
)
from agentflow_core.slack.agent_bridge import (
    SLACK_CONVERSATION_ORIGIN_TYPE,
    SlackAgentBridge,
    SlackOutputDeliveryError,
    slack_conversation_title,
)
from agentflow_core.slack.assistant_surface import (
    SLACK_ASSISTANT_LOADING_MESSAGES,
    SLACK_ASSISTANT_PROMPT_ROUTES,
    SLACK_ASSISTANT_WORKING_STATUS,
    seed_assistant_thread,
    set_assistant_follow_up_prompts,
    set_assistant_thread_status,
    set_assistant_thread_title,
)
from agentflow_core.slack.events import (
    SLACK_NOTICE_METADATA,
    SLACK_THREAD_GRANT_SOURCE,
    SlackAssistantContext,
    SlackRoute,
    SlackTurn,
    regenerate_message_id,
    slack_file_ids,
    slack_origin_id,
)
from agentflow_core.slack.file_delivery import SlackOutputPart, SlackResponseDelivery, queue_response_delivery
from agentflow_core.slack.file_ingest import SlackFileIngestError, ingest_slack_file
from agentflow_core.slack.follow_up_prompts import (
    build_slack_follow_up_messages,
    generate_slack_follow_up_prompts,
)
from agentflow_core.slack.identity import slack_bot_identity
from agentflow_core.slack.interactive import (
    INTERRUPTED_NOTICE_TEXT,
    REGENERATE_ALREADY_UPDATED_TEXT,
    REGENERATING_NOTICE_TEXT,
    SlackRegenerateAction,
    SlackRegenerateRequest,
    build_interrupted_notice_blocks,
    build_regenerating_notice_blocks,
)
from agentflow_core.slack.mrkdwn import parse_slack_mrkdwn_mentions
from agentflow_core.slack.slack_integration_service import (
    SlackIntegrationService,
    SlackUserLinkAssignmentConflictError,
    get_slack_integration_service,
)
from agentflow_core.slack.stream_sink import (
    SlackStreamError,
    _call_slack_api,
    _ensure_ok,
    post_slack_blocks_message,
    post_slack_message,
    update_slack_blocks_message,
)
from agentflow_core.slack.views import (
    SlackViewSubmission,
    SlackViewSubmissionContext,
    bind_view,
    get_slack_view_submission_handler,
    view_acknowledgement,
)
from agentflow_core.slack.workspace_access import SlackWorkspaceAccessService
from agentflow_core.utils.conversation_links import conversation_url
from agentflow_core.utils.http_client import create_http_client
from agentflow_core.utils.principal_ref import SLACK_BOT_PROVIDER

logger = get_logger()

UNMAPPED_SLACK_USER_MESSAGE = (
    "I can see this Slack message, but your Slack user is not linked to an AgentFlow user yet. "
    "Ask an AgentFlow tenant admin to link your Slack profile by email."
)
_OWNER_GRANT_UPSERT_ERROR = "Owner grants cannot be changed through conversation grant upserts"
_SLACK_ROUTES = frozenset(get_args(SlackRoute))
_SLACK_METADATA_STRING_MAX_LENGTH = 255
_SLACK_ASSISTANT_CONTEXT_METADATA_KEY = "assistant_context"
_SLACK_ASSISTANT_CONTEXT_REF_RELATIONSHIP = "active_context"
_SLACK_ASSISTANT_CONTEXT_REF_SOURCE = "assistant_context"
_SLACK_ASSISTANT_CONTEXT_INACCESSIBLE_ERRORS = frozenset(
    {
        "channel_not_found",
        "missing_scope",
        "method_not_supported",
        "not_allowed_token_type",
        "not_in_channel",
        "unknown_method",
    }
)


@dataclass(frozen=True)
class _ValidatedSlackOrigin:
    origin_id: str
    metadata: dict[str, Any]
    route: SlackRoute
    team_id: str
    channel_id: str
    thread_ts: str
    user_id: str | None


@dataclass(frozen=True)
class _ResolvedTurnContext:
    """Installation/user resolution shared by the turn and regenerate paths.

    ``slack_client``/``bot_token`` are always present (the installation gate passed).
    ``principal_user_id`` identifies the linked account or verified workspace member.
    It is absent when neither access path is authorized.
    """

    slack_client: Any
    bot_token: str
    principal_user_id: str | None
    email: str | None
    display_name: str | None
    charged_principal_id: str | None = None
    access_error: str | None = None

    @property
    def is_mapped(self) -> bool:
        return self.principal_user_id is not None


@dataclass(frozen=True)
class _ResolvedAssistantContext:
    turn: SlackTurn
    had_candidate: bool
    should_persist: bool


class SlackChannelRuntime(ChannelRuntimeService, Protocol):
    """The channel runtime a Slack turn streams through; it records the conversation the turn ran in."""

    last_conversation_id: str | None


class SlackChannelRuntimeFactory(Protocol):
    """Builds the app-owned channel runtime for one verified Slack actor (``AgentFlowChannelRuntimeService``)."""

    def __call__(
        self,
        *,
        bot_provider: str,
        budget_source_version: str,
        tenant_id: str,
        principal_user_id: str,
        email: str | None,
        name: str | None,
        charged_principal_id: str | None,
        peer_conversation_id: str | None = None,
    ) -> SlackChannelRuntime: ...


class SlackAgentTurnHandler:
    """Resolve Slack installation/user state, ingest files, and run an AgentFlow turn."""

    def __init__(
        self,
        *,
        tenant_id: str,
        slack_client: Any,
        runtime_factory: SlackChannelRuntimeFactory,
        agent_ref: str | None = None,
        integration_service: SlackIntegrationService | None = None,
        slack_client_factory: Callable[[str], Any] | None = None,
    ) -> None:
        self._tenant_id = tenant_id
        self._slack_client = slack_client
        self._runtime_factory = runtime_factory
        self._slack_client_factory = slack_client_factory
        self._agent_ref = agent_ref
        self._integration_service = integration_service or get_slack_integration_service()

    async def _resolve_turn_context(
        self,
        *,
        slack_team_id: str,
        slack_user_id: str | None,
        peer: SlackBot | None = None,
    ) -> _ResolvedTurnContext:
        """Gate the installation and resolve the bot client plus the acting user link.

        Both the turn and regenerate paths share this so the installation gate and user
        resolution stay in one place; the returned ``is_mapped`` flag lets each caller
        post its own distinct unmapped-user notice through the resolved client.
        """
        await self._integration_service.require_enabled_installation(
            tenant_id=self._tenant_id,
            slack_team_id=slack_team_id,
        )
        tokens = await self._integration_service.get_installation_tokens(
            tenant_id=self._tenant_id,
            slack_team_id=slack_team_id,
        )
        slack_client = self._client_for_token(tokens.bot_token)
        charged_principal_id = slack_bot_identity(self._tenant_id, self._integration_service.bot_id).user_id
        if peer is not None:
            return _ResolvedTurnContext(
                slack_client=slack_client,
                bot_token=tokens.bot_token,
                principal_user_id=slack_bot_identity(self._tenant_id, peer.id).user_id,
                email=None,
                display_name=peer.name,
                charged_principal_id=charged_principal_id,
            )
        user_link = None
        if slack_user_id:
            user_link = await self._integration_service.find_user_link_by_slack_user(
                tenant_id=self._tenant_id,
                slack_team_id=slack_team_id,
                slack_user_id=slack_user_id,
            )
        await self._integration_service.require_bot(tenant_id=self._tenant_id)
        member = None
        access = SlackWorkspaceAccessService()
        if await access.enabled(tenant_id=self._tenant_id, team_id=slack_team_id):
            if slack_user_id is None:
                raise ValueError("Workspace bot requests require a Slack member.")
            try:
                member = await access.verify_member(
                    slack_client=slack_client,
                    team_id=slack_team_id,
                    user_id=slack_user_id,
                )
            except (ValueError, SlackStreamError) as exc:
                return _ResolvedTurnContext(
                    slack_client,
                    tokens.bot_token,
                    None,
                    None,
                    None,
                    access_error=f"Workspace bot access could not be verified: {redact_text(str(exc))}",
                )
            if user_link is None:
                matched_principal = await access.matching_principal(
                    tenant_id=self._tenant_id,
                    team_id=slack_team_id,
                    user_id=slack_user_id,
                    email=member.email,
                )
                if matched_principal is not None:
                    try:
                        user_link = await self._integration_service.upsert_user_link(
                            tenant_id=self._tenant_id,
                            slack_team_id=slack_team_id,
                            slack_user_id=slack_user_id,
                            principal_id=matched_principal,
                            email=member.email,
                            display_name=member.display_name,
                            linked_by_user_id=charged_principal_id,
                        )
                    except SlackUserLinkAssignmentConflictError:
                        logger.warning(
                            "Automatic Slack account match conflicts with an existing link",
                            event="slack_account_match_conflict",
                        )
        resolved_user = user_link if user_link is not None else member
        return _ResolvedTurnContext(
            slack_client=slack_client,
            bot_token=tokens.bot_token,
            principal_user_id=str(resolved_user.principal_id) if resolved_user is not None else None,
            email=resolved_user.email if resolved_user is not None else None,
            display_name=resolved_user.display_name if resolved_user is not None else None,
            charged_principal_id=charged_principal_id,
        )

    def _build_runtime(
        self, context: _ResolvedTurnContext, *, peer_conversation_id: str | None = None
    ) -> SlackChannelRuntime:
        return self._runtime_factory(
            bot_provider=SLACK_BOT_PROVIDER,
            budget_source_version="slack-workspace-access/v1",
            tenant_id=self._tenant_id,
            principal_user_id=_require_mapped(context.principal_user_id),
            email=context.email,
            name=context.display_name,
            charged_principal_id=context.charged_principal_id,
            **({"peer_conversation_id": peer_conversation_id} if peer_conversation_id else {}),
        )

    async def _resolve_runtime_agent_id(self, conversation_id: str | None = None) -> str:
        if conversation_id is not None:
            conversation = await ConversationService.get_conversation(conversation_id)
            if conversation is None or conversation.agent_id is None:
                raise RuntimeError("Slack conversation no longer exists.")
            return conversation.agent_id
        agent_ref = self._agent_ref
        if agent_ref is None:
            bot = await self._integration_service.require_bot(tenant_id=self._tenant_id)
            agent_ref = str(bot.agent_id)
        configured_agent_id = await resolve_agent_db_id_by_name_or_id(agent_ref)
        if configured_agent_id is not None:
            return configured_agent_id

        raise RuntimeError(f"Slack runtime agent ref '{self._agent_ref}' could not be resolved for tenant")

    async def _grant_thread_editor(self, *, conversation_id: str, principal_id: str) -> None:
        """Grant the resolved user thread-editor access (shared turn/regenerate parity)."""
        try:
            await ConversationService.upsert_grant(
                conversation_id=conversation_id,
                grantee_type="user",
                grantee_id=principal_id,
                access_level="editor",
                grant_source=SLACK_THREAD_GRANT_SOURCE,
                granted_by_user_id=principal_id,
            )
        except ValueError as exc:
            if str(exc) == _OWNER_GRANT_UPSERT_ERROR:
                return
            raise

    async def handle_turn(self, turn: SlackTurn) -> None:
        if turn.route == "slash_command":
            await self._handle_command(turn)
            return
        if turn.thread_ts is None:
            raise ValueError("Slack thread timestamp is required.")
        binding = await self._integration_service.get_thread_binding(
            tenant_id=self._tenant_id,
            slack_team_id=turn.team_id,
            slack_channel_id=turn.channel_id,
            slack_thread_ts=turn.thread_ts,
        )
        peer = None
        if turn.route == "message.thread":
            if binding is None:
                return
            bot = await self._integration_service.require_bot(tenant_id=self._tenant_id)
            scope = {"channel": "channels:history", "group": "groups:history", "mpim": "mpim:history"}[
                turn.raw_event["channel_type"]
            ]
            if scope not in bot.bot_scopes:
                return
            if turn.bot_id:
                peer = await self._integration_service.claim_peer_turn(
                    self._tenant_id, binding, _require_slack_user(turn.user_id), turn.message_ts
                )
                if peer is None:
                    return
            if "app_mentions:read" in bot.bot_scopes and "<@" in turn.text:
                installation = await self._integration_service.get_installation(
                    tenant_id=self._tenant_id, slack_team_id=turn.team_id
                )
                # Slack can send both event forms; the mention route owns an explicit bot mention.
                if installation is not None and any(
                    mention.kind == "user" and mention.id == installation.bot_user_id
                    for mention in parse_slack_mrkdwn_mentions(turn.text, allow_broad_mentions=True)
                ):
                    if peer is None:
                        return
                    turn = replace(
                        turn, route="app_mention", origin_metadata={**turn.origin_metadata, "route": "app_mention"}
                    )
        context = await self._resolve_turn_context(slack_team_id=turn.team_id, slack_user_id=turn.user_id, peer=peer)
        await self._handle_thread_turn(turn, context, binding=binding)

    async def _handle_thread_turn(
        self, turn: SlackTurn, context: _ResolvedTurnContext, *, binding: SlackThreadBinding | None
    ) -> None:
        await seed_assistant_thread(context.slack_client, turn)
        if not context.is_mapped:
            await post_slack_message(
                context.slack_client,
                channel_id=turn.channel_id,
                thread_ts=turn.thread_ts,
                text=context.access_error or UNMAPPED_SLACK_USER_MESSAGE,
            )
            return
        principal_id = _require_mapped(context.principal_user_id)

        conversation_id = str(binding.conversation_id) if binding is not None else None
        assistant_resolution = await self._resolve_assistant_context(
            turn=turn,
            slack_client=context.slack_client,
            stored_context=_assistant_context_from_binding(binding),
        )
        turn = assistant_resolution.turn
        should_claim_thread = bool(turn.text or turn.file_ids or turn.assistant_context is not None)
        if binding is None and not should_claim_thread:
            return

        agent_id = (
            await self._resolve_runtime_agent_id(conversation_id)
            if binding is None or turn.text or turn.file_ids
            else None
        )
        if binding is None:
            conversation_id, claimed_thread = await self._claim_thread_conversation(
                turn,
                principal_id=principal_id,
                agent_id=agent_id or await self._resolve_runtime_agent_id(),
                slack_client=context.slack_client,
            )
            if claimed_thread and deployment_settings.WEB_BASE_URL is not None:
                url = conversation_url(deployment_settings.WEB_BASE_URL, conversation_id, tenant_id=self._tenant_id)
                try:
                    await context.slack_client.chat_postMessage(
                        channel=turn.channel_id,
                        thread_ts=turn.thread_ts,
                        text=f"<{url}|Open conversation in the app>",
                        metadata=SLACK_NOTICE_METADATA,
                        unfurl_links=False,
                        unfurl_media=False,
                    )
                except SlackApiError as exc:
                    logger.warning(
                        f"Slack conversation link could not be delivered: {redact_text(str(exc))}",
                        event="slack_conversation_link_failed",
                        data={"conversation_id": conversation_id},
                    )
        elif conversation_id is not None and assistant_resolution.had_candidate:
            if assistant_resolution.should_persist:
                await self._persist_thread_assistant_context(turn)
            await ConversationService.sync_context_refs(
                conversation_id=conversation_id,
                context_refs=[dict(ref) for ref in turn.context_refs] or None,
            )
        if conversation_id is not None:
            await self._grant_thread_editor(conversation_id=conversation_id, principal_id=principal_id)

        if not turn.text and not turn.file_ids:
            return
        if agent_id is None:
            agent_id = await self._resolve_runtime_agent_id()
        if not turn.bot_id and turn.route in {"app_mention", "message.thread"} and conversation_id is not None:
            await self._integration_service.start_human_turn(self._tenant_id, conversation_id, turn.message_ts)
        await set_assistant_thread_title(context.slack_client, turn)

        try:
            attachment_ids = await self._ingest_files(
                turn,
                principal_id=principal_id,
                bot_token=context.bot_token,
                slack_client=context.slack_client,
                conversation_id=conversation_id,
                agent_id=agent_id,
            )
        except SlackFileIngestError as exc:
            await post_slack_message(
                context.slack_client,
                channel_id=turn.channel_id,
                thread_ts=turn.thread_ts,
                text=f"I could not read the Slack file for this request: {exc}",
            )
            return

        runtime = self._build_runtime(context, peer_conversation_id=conversation_id if turn.bot_id else None)
        await set_assistant_thread_status(
            context.slack_client,
            turn,
            SLACK_ASSISTANT_WORKING_STATUS,
            loading_messages=SLACK_ASSISTANT_LOADING_MESSAGES,
        )
        assistant_text: str | None = None
        try:
            bridge = SlackAgentBridge(
                runtime_service=runtime,
                slack_client=context.slack_client,
                agent_ref=agent_id,
                artifact_callback=self._artifact_delivery_callback(turn, context, runtime),
                status_callback=self._assistant_status_callback(context.slack_client, turn),
            )
            assistant_text = await bridge.handle_turn(
                self._runtime_turn(turn), attachment_ids=attachment_ids, conversation_id=conversation_id
            )
        finally:
            await set_assistant_thread_status(context.slack_client, turn, "")
        if assistant_text and conversation_id is not None:
            if turn.route in {"app_mention", "message.thread"} and turn.thread_ts and bridge.delivered_ts:
                await self._integration_service.notify_thread_peers(
                    self._tenant_id,
                    turn.team_id,
                    turn.channel_id,
                    turn.thread_ts,
                    bridge.delivered_ts,
                    turn.raw_event.get("channel_type"),
                )
            await self._set_generated_follow_up_prompts(
                slack_client=context.slack_client,
                turn=turn,
                agent_id=agent_id,
                conversation_id=conversation_id,
                assistant_text=assistant_text,
            )

    def _artifact_delivery_callback(
        self,
        turn: SlackTurn,
        context: _ResolvedTurnContext,
        runtime: SlackChannelRuntime,
        *,
        progress_ts: str | None = None,
    ):
        async def deliver(content: str, message_ts: str | None) -> bool:
            conversation_id = runtime.last_conversation_id
            if conversation_id is None:
                raise RuntimeError("Slack output has no persisted conversation.")
            artifacts = await ArtifactService.get_artifacts_by_conversation(conversation_id)
            by_id = {artifact.id: artifact for artifact in artifacts}
            parts: list[SlackOutputPart] = []
            file_ids: dict[str, None] = {}
            cursor = 0
            for marker in iter_artifact_markers(content):
                if marker.start() > cursor:
                    parts.append(SlackOutputPart(kind="text", value=content[cursor : marker.start()]))
                artifact = by_id.get(marker.group("artifact_id"))
                if artifact is not None and artifact.state.get("stream_status") == "complete":
                    keys = artifact_server_managed_content_keys(artifact.artifact_type)
                    for file_id in sorted(
                        collect_file_ids_from_artifact_content(
                            {key: value for key, value in artifact.content.items() if key in keys}
                        )
                    ):
                        file_ids[file_id] = None
                        parts.append(SlackOutputPart(kind="file", value=file_id))
                cursor = marker.end()
            if not file_ids:
                return False
            if cursor < len(content):
                parts.append(SlackOutputPart(kind="text", value=content[cursor:]))
            await queue_response_delivery(
                SlackResponseDelivery(
                    tenant_id=self._tenant_id,
                    bot_id=self._integration_service.bot_id,
                    team_id=turn.team_id,
                    channel_id=turn.channel_id,
                    thread_ts=turn.thread_ts,
                    user_id=_require_slack_user(turn.user_id),
                    principal_user_id=_require_mapped(context.principal_user_id),
                    conversation_id=conversation_id,
                    parts=parts,
                    file_ids=list(file_ids),
                    progress_ts=progress_ts,
                    message_ts=message_ts,
                )
            )
            return True

        return deliver

    async def _handle_command(self, turn: SlackTurn) -> None:
        if turn.user_id is None:
            raise ValueError("Slack commands require a user.")
        context = await self._resolve_turn_context(slack_team_id=turn.team_id, slack_user_id=turn.user_id)
        if not context.is_mapped:
            await context.slack_client.chat_postEphemeral(
                channel=turn.channel_id,
                user=turn.user_id,
                text=context.access_error or UNMAPPED_SLACK_USER_MESSAGE,
            )
            return
        # Keep the root message: it anchors both Slack replies and the app conversation.
        root = await context.slack_client.chat_postMessage(
            channel=turn.channel_id,
            text=f"<@{turn.user_id}> started {turn.origin_metadata['command']}",
            unfurl_links=False,
            unfurl_media=False,
        )
        thread_ts = root["ts"]
        if not isinstance(thread_ts, str) or not thread_ts:
            raise RuntimeError("Slack did not acknowledge the thread message.")
        threaded_turn = replace(
            turn,
            thread_ts=thread_ts,
            origin_id=slack_origin_id(team_id=turn.team_id, channel_id=turn.channel_id, thread_ts=thread_ts),
            origin_metadata={**turn.origin_metadata, "thread_ts": thread_ts},
        )
        await self._handle_thread_turn(threaded_turn, context, binding=None)

    async def _authorize_action(
        self, action: SlackMessageAction
    ) -> tuple[_ResolvedTurnContext, str, SlackThreadBinding] | None:
        """Admit a click only for an authorized user on this bot's own message in its existing thread."""
        context = await self._resolve_turn_context(slack_team_id=action.team_id, slack_user_id=action.user_id)
        if not context.is_mapped:
            await context.slack_client.chat_postEphemeral(
                channel=action.channel_id,
                user=action.user_id,
                text=context.access_error or UNMAPPED_SLACK_USER_MESSAGE,
            )
            return None
        binding = await self._integration_service.get_thread_binding(
            tenant_id=self._tenant_id,
            slack_team_id=action.team_id,
            slack_channel_id=action.channel_id,
            slack_thread_ts=action.thread_ts,
        )
        if binding is None:
            raise ValueError("Slack button requires an existing bot-owned thread.")
        installation = await self._integration_service.get_installation(
            tenant_id=self._tenant_id, slack_team_id=action.team_id
        )
        if installation is None or action.message_author_id != installation.bot_user_id:
            raise ValueError("Slack button message was not posted by this bot.")
        return context, _require_mapped(context.principal_user_id), binding

    async def handle_action(self, action: SlackMessageAction) -> None:
        """Invoke registered buttons only for an authorized user in this bot's existing thread."""
        authorized = await self._authorize_action(action)
        if authorized is None:
            return
        context, principal_id, binding = authorized
        conversation_id = str(binding.conversation_id)
        await self._grant_thread_editor(conversation_id=conversation_id, principal_id=principal_id)
        follow_up = await get_slack_action_handler(action.action_id)(
            SlackActionContext(
                tenant_id=self._tenant_id,
                bot_id=self._integration_service.bot_id,
                principal_id=principal_id,
                conversation_id=conversation_id,
                action=action,
                slack_client=context.slack_client,
            )
        )
        if follow_up is not None:
            await self._handle_thread_turn(action.to_turn(follow_up), context, binding=binding)

    async def open_action_view(self, action: SlackMessageAction, *, trigger_id: str) -> None:
        """Open a registered view button's modal inline, before its ``trigger_id`` expires."""
        authorized = await self._authorize_action(action)
        if authorized is None:
            return
        context, principal_id, binding = authorized
        view = await get_slack_view_opener(action.action_id)(
            SlackActionContext(
                tenant_id=self._tenant_id,
                bot_id=self._integration_service.bot_id,
                principal_id=principal_id,
                conversation_id=str(binding.conversation_id),
                action=action,
                slack_client=context.slack_client,
            )
        )
        if view is not None:
            await context.slack_client.views_open(trigger_id=trigger_id, view=bind_view(view, action))

    async def handle_view_submission(
        self, submission: SlackViewSubmission, action: SlackMessageAction
    ) -> dict[str, Any]:
        """Run a modal's submission handler as the linked user and return Slack's acknowledgement body."""
        authorized = await self._authorize_action(action)
        if authorized is None:
            return {"response_action": "clear"}
        context, principal_id, binding = authorized
        conversation_id = str(binding.conversation_id)
        await self._grant_thread_editor(conversation_id=conversation_id, principal_id=principal_id)
        response = await get_slack_view_submission_handler(submission.callback_id)(
            SlackViewSubmissionContext(
                tenant_id=self._tenant_id,
                bot_id=self._integration_service.bot_id,
                principal_id=principal_id,
                conversation_id=conversation_id,
                action=action,
                submission=submission,
                slack_client=context.slack_client,
            )
        )
        return view_acknowledgement(response, action)

    async def handle_regenerate(self, action: SlackRegenerateAction) -> None:
        """Re-run a thread's failed turn when a participant clicks the Regenerate button.

        Any thread participant may trigger this: the conversation is thread-bound (not
        user-bound), so the clicking Slack user runs the re-attempt under their own link.
        """
        target = action.target
        context = await self._resolve_turn_context(
            slack_team_id=target.team_id,
            slack_user_id=action.clicked_by_user_id,
        )
        if not context.is_mapped:
            await self._notice_failure(
                context.slack_client, action, context.access_error or UNMAPPED_SLACK_USER_MESSAGE
            )
            return
        principal_id = _require_mapped(context.principal_user_id)
        slack_client = context.slack_client

        binding = await self._integration_service.get_thread_binding(
            tenant_id=self._tenant_id,
            slack_team_id=target.team_id,
            slack_channel_id=target.channel_id,
            slack_thread_ts=target.thread_ts,
        )
        if binding is None:
            await self._notice_failure(
                slack_client,
                action,
                "I couldn't regenerate: this Slack thread is no longer linked to a conversation.",
            )
            return
        conversation_id = str(binding.conversation_id)

        target_part = await ConversationService.get_conversation_part(target.user_part_id)
        if (
            target_part is None
            or target_part.conversation_id != conversation_id
            or target_part.part_type != "user"
            or target_part.replaced_at is not None
            or not target_part.content
        ):
            await self._notice_failure(slack_client, action, REGENERATE_ALREADY_UPDATED_TEXT)
            return

        # Disable the button before re-running so a second click cannot double-fire. A
        # failed disable must not abort the re-run: the cascade's already-replaced guard
        # still prevents a double-fire, so log and proceed.
        try:
            await self._update_notice(slack_client, action, REGENERATING_NOTICE_TEXT)
        except Exception:
            logger.exception(
                "Failed to disable Slack regenerate notice before re-run; proceeding",
                event="slack_regenerate_notice_disable_failed",
                data={"channel_id": action.notice_channel_id, "thread_ts": target.thread_ts},
            )

        # The notice is now disabled ("Regenerating…"). Any failure between here and the
        # bridge's own in-stream failure handling (grant, runtime build, turn build, or the
        # bridge dispatch raising before it enters its try/except) would otherwise strand the
        # user on a permanently-stuck "Regenerating…" notice with no terminal state. Re-post
        # an interrupted notice + Regenerate button targeting the still-live original part so
        # the user can retry. The bridge swallows its own in-stream failures, so this only
        # fires on a pre-stream throw and never double-posts.
        try:
            await self._run_regenerate_rerun(
                action=action,
                target=target,
                binding=binding,
                context=context,
                conversation_id=conversation_id,
                principal_id=principal_id,
                text=target_part.content,
            )
        except SlackOutputDeliveryError:
            raise
        except Exception:
            logger.exception(
                "Slack regenerate re-run failed before streaming; restoring interrupted notice",
                event="slack_regenerate_rerun_failed",
                data={
                    "channel_id": action.notice_channel_id,
                    "thread_ts": target.thread_ts,
                    "user_part_id": target.user_part_id,
                },
            )
            await self._post_regenerate_recovery_notice(slack_client, action, target)

    async def _run_regenerate_rerun(
        self,
        *,
        action: SlackRegenerateAction,
        target: SlackRegenerateRequest,
        binding: Any,
        context: _ResolvedTurnContext,
        conversation_id: str,
        principal_id: str,
        text: str,
    ) -> None:
        await self._grant_thread_editor(conversation_id=conversation_id, principal_id=principal_id)
        runtime = self._build_runtime(context)
        # The override is the single source of truth for the re-run's persisted user-part
        # id: it is set on the turn and passed as the message_id_override so the failure
        # notice's Regenerate button chains to the live part, not the replaced original.
        effective_message_id = regenerate_message_id(
            team_id=target.team_id,
            channel_id=target.channel_id,
            user_part_id=target.user_part_id,
        )
        stored_assistant_context = _assistant_context_from_binding(binding)
        turn = _regenerate_turn(
            target=target,
            text=text,
            user_id=action.clicked_by_user_id,
            message_id=effective_message_id,
            route=_binding_route(binding),
        )
        assistant_resolution = await self._resolve_assistant_context(
            turn=turn,
            slack_client=context.slack_client,
            stored_context=stored_assistant_context,
        )
        turn = assistant_resolution.turn
        if assistant_resolution.should_persist:
            await self._persist_thread_assistant_context(turn)
        agent_id = await self._resolve_runtime_agent_id(conversation_id)
        await set_assistant_thread_status(
            context.slack_client,
            turn,
            SLACK_ASSISTANT_WORKING_STATUS,
            loading_messages=SLACK_ASSISTANT_LOADING_MESSAGES,
        )
        try:
            assistant_text = await SlackAgentBridge(
                runtime_service=runtime,
                slack_client=context.slack_client,
                agent_ref=agent_id,
                artifact_callback=self._artifact_delivery_callback(turn, context, runtime),
                status_callback=self._assistant_status_callback(context.slack_client, turn),
            ).handle_turn(
                self._runtime_turn(turn),
                conversation_id=conversation_id,
                message_id_override=self._runtime_turn(turn).message_id,
                regenerate_after_user_part_id=target.user_part_id,
            )
        finally:
            await set_assistant_thread_status(context.slack_client, turn, "")
        if assistant_text:
            await self._set_generated_follow_up_prompts(
                slack_client=context.slack_client,
                turn=turn,
                agent_id=agent_id,
                conversation_id=conversation_id,
                assistant_text=assistant_text,
            )

    async def _set_generated_follow_up_prompts(
        self,
        *,
        slack_client: Any,
        turn: SlackTurn,
        agent_id: str,
        conversation_id: str,
        assistant_text: str,
    ) -> None:
        if turn.route not in SLACK_ASSISTANT_PROMPT_ROUTES:
            return
        messages = await build_slack_follow_up_messages(
            conversation_id=conversation_id,
            turn=turn,
            assistant_text=assistant_text,
        )
        prompts = await generate_slack_follow_up_prompts(
            tenant_id=self._tenant_id,
            agent_id=agent_id,
            conversation_id=conversation_id,
            messages=messages,
        )
        await set_assistant_follow_up_prompts(slack_client, turn, prompts=prompts)

    def _assistant_status_callback(self, slack_client: Any, turn: SlackTurn) -> Callable[[str], Awaitable[None]]:
        async def update_status(status: str) -> None:
            await set_assistant_thread_status(slack_client, turn, status)

        return update_status

    async def _post_regenerate_recovery_notice(
        self,
        slack_client: Any,
        action: SlackRegenerateAction,
        target: SlackRegenerateRequest,
    ) -> None:
        """Re-post an actionable interrupted notice after a pre-stream regenerate failure.

        The original user part has not been replaced (the cascade only replaces it once the
        re-run streams), so the button targets ``target.user_part_id`` and the user can retry.
        """
        try:
            await post_slack_blocks_message(
                slack_client,
                channel_id=action.notice_channel_id,
                thread_ts=target.thread_ts,
                text=INTERRUPTED_NOTICE_TEXT,
                blocks=build_interrupted_notice_blocks(target),
            )
        except Exception:
            logger.exception(
                "Failed to post Slack regenerate recovery notice",
                event="slack_regenerate_recovery_notice_failed",
                data={"channel_id": action.notice_channel_id, "thread_ts": target.thread_ts},
            )

    async def _notice_failure(self, slack_client: Any, action: SlackRegenerateAction, text: str) -> None:
        """Replace the notice with a non-actionable failure message, or post a fresh one."""
        try:
            await self._update_notice(slack_client, action, text)
        except Exception:
            logger.exception(
                "Failed to update Slack regenerate notice",
                event="slack_regenerate_notice_update_failed",
                data={"channel_id": action.notice_channel_id, "thread_ts": action.target.thread_ts},
            )
            await post_slack_message(
                slack_client,
                channel_id=action.notice_channel_id,
                thread_ts=action.target.thread_ts,
                text=text,
            )

    async def _update_notice(self, slack_client: Any, action: SlackRegenerateAction, text: str) -> None:
        if not action.notice_message_ts:
            await post_slack_message(
                slack_client,
                channel_id=action.notice_channel_id,
                thread_ts=action.target.thread_ts,
                text=text,
            )
            return
        await update_slack_blocks_message(
            slack_client,
            channel_id=action.notice_channel_id,
            ts=action.notice_message_ts,
            text=text,
            blocks=build_regenerating_notice_blocks(text),
        )

    def _client_for_token(self, bot_token: str) -> Any:
        if self._slack_client_factory is not None:
            return self._slack_client_factory(bot_token)
        return self._slack_client

    async def _ingest_files(
        self,
        turn: SlackTurn,
        *,
        principal_id: str,
        bot_token: str,
        slack_client: Any,
        conversation_id: str | None,
        agent_id: str | None = None,
    ) -> list[str] | None:
        file_ids = turn.file_ids
        if turn.thread_ts and turn.thread_ts != turn.message_ts:
            # A bound follow-up can be the first turn to see the parent, including on pre-existing threads.
            try:
                history = _ensure_ok(
                    await _call_slack_api(
                        slack_client,
                        "conversations.history",
                        channel=turn.channel_id,
                        latest=turn.thread_ts,
                        inclusive=True,
                        limit=1,
                    )
                )
            except SlackStreamError as exc:
                logger.info(
                    f"Slack parent lookup unavailable: {redact_text(str(exc))}",
                    event="slack_parent_lookup_unavailable",
                )
            else:
                for parent in history["messages"]:
                    if parent["ts"] == turn.thread_ts:
                        file_ids = tuple(dict.fromkeys((*file_ids, *slack_file_ids(parent))))
                        break
        if not file_ids:
            return None
        if len(file_ids) > MAX_ATTACHMENT_FILE_COUNT:
            raise SlackFileIngestError(f"Slack turns support at most {MAX_ATTACHMENT_FILE_COUNT} attachments")
        resolved_agent_id = agent_id or await self._resolve_runtime_agent_id()
        attachment_ids: list[str] = []
        async with create_http_client(timeout=30) as session:
            for file_id in file_ids:
                try:
                    result = await ingest_slack_file(
                        file_id,
                        agent_id=resolved_agent_id,
                        conversation_id=conversation_id,
                        tenant=self._tenant_id,
                        uploaded_by_user_id=principal_id,
                        client=slack_client,
                        session=session,
                        bearer_token=bot_token,
                        max_size_bytes=MAX_ATTACHMENT_FILE_SIZE_BYTES,
                    )
                except SlackFileIngestError:
                    raise
                attachment_id = result.get("file_id")
                if not isinstance(attachment_id, str) or not attachment_id:
                    raise SlackFileIngestError("Attachment ingestion returned no file_id")
                attachment_ids.append(attachment_id)
        return attachment_ids or None

    async def _resolve_assistant_context(
        self,
        *,
        turn: SlackTurn,
        slack_client: Any,
        stored_context: SlackAssistantContext | None,
    ) -> _ResolvedAssistantContext:
        event_context = turn.assistant_context or turn.assistant_context_candidate
        event_context_present = event_context is not None
        candidate = event_context or stored_context
        if candidate is None:
            return _ResolvedAssistantContext(turn=turn, had_candidate=False, should_persist=False)

        context_ref = await _assistant_context_ref(slack_client=slack_client, turn=turn, context=candidate)
        if context_ref is None:
            return _ResolvedAssistantContext(
                turn=_without_assistant_context(
                    turn,
                    cleared_context=candidate,
                    reason="active_context_ref_unavailable",
                ),
                had_candidate=True,
                should_persist=event_context_present or stored_context is not None,
            )

        return _ResolvedAssistantContext(
            turn=_with_assistant_context(turn, context=candidate, context_ref=context_ref),
            had_candidate=True,
            should_persist=event_context_present,
        )

    async def _persist_thread_assistant_context(self, turn: SlackTurn) -> None:
        if turn.thread_ts is None:  # handle_turn already requires it; the binding update raised the same ValueError
            raise ValueError("Slack thread timestamp is required.")
        await self._integration_service.update_thread_binding_metadata(
            tenant_id=self._tenant_id,
            slack_team_id=turn.team_id,
            slack_channel_id=turn.channel_id,
            slack_thread_ts=turn.thread_ts,
            extra_metadata={
                _SLACK_ASSISTANT_CONTEXT_METADATA_KEY: (
                    turn.assistant_context.to_metadata() if turn.assistant_context is not None else None
                )
            },
            last_slack_message_ts=turn.message_ts,
        )

    async def _claim_thread_conversation(
        self, turn: SlackTurn, *, principal_id: str, agent_id: str, slack_client: Any
    ) -> tuple[str, bool]:
        origin = _validated_slack_origin(turn)
        channel_name = await _slack_thread_channel_name(turn, slack_client)
        metadata = {**origin.metadata, "slack_bot_id": str(self._integration_service.bot_id)}
        if channel_name:
            metadata["channel_name"] = channel_name
        conversation, _ = await ConversationService.get_or_create_conversation_by_origin(
            owner_user_id=principal_id,
            origin_type=SLACK_CONVERSATION_ORIGIN_TYPE,
            origin_id=self._runtime_turn(turn).origin_id,
            title=slack_conversation_title(turn.text),
            agent_id=agent_id,
            origin_metadata=metadata,
            context_refs=[dict(ref) for ref in turn.context_refs] or None,
        )
        binding, created_binding = await self._integration_service.get_or_create_thread_binding(
            tenant_id=self._tenant_id,
            slack_team_id=origin.team_id,
            slack_channel_id=origin.channel_id,
            slack_thread_ts=origin.thread_ts,
            conversation_id=conversation.id,
            created_by_slack_user_id=origin.user_id,
            created_by_user_id=principal_id,
            extra_metadata=_thread_binding_metadata(turn, origin),
        )
        if not created_binding and turn.assistant_context is not None:
            updated_binding = await self._integration_service.update_thread_binding_metadata(
                tenant_id=self._tenant_id,
                slack_team_id=origin.team_id,
                slack_channel_id=origin.channel_id,
                slack_thread_ts=origin.thread_ts,
                extra_metadata={_SLACK_ASSISTANT_CONTEXT_METADATA_KEY: turn.assistant_context.to_metadata()},
                last_slack_message_ts=turn.message_ts,
            )
            if updated_binding is not None:
                binding = updated_binding
        return str(binding.conversation_id), created_binding

    def _runtime_turn(self, turn: SlackTurn) -> SlackTurn:
        bot_id = str(self._integration_service.bot_id)
        return replace(
            turn,
            origin_id=f"slack-bot:{bot_id}:{turn.origin_id}",
            message_id=f"slack-bot:{bot_id}:{turn.message_id}",
            origin_metadata={**turn.origin_metadata, "slack_bot_id": bot_id},
        )


def _require_slack_user(user_id: str | None) -> str:
    if user_id is None:  # SlackResponseDelivery validation rejected a missing user with a ValueError
        raise ValueError("Slack response delivery requires the requesting Slack user")
    return user_id


def _require_mapped(principal_id: str | None) -> str:
    if principal_id is None:
        raise ValueError("Slack turn context is not mapped to an AgentFlow user")
    return principal_id


async def _slack_thread_channel_name(turn: SlackTurn, slack_client: Any) -> str | None:
    if not turn.channel_id.startswith(("C", "G")) or turn.raw_event.get("channel_type") == "mpim":
        return None
    if turn.route == "slash_command":
        name = turn.raw_payload.get("channel_name")
        if isinstance(name, str) and name.strip() and name not in {"privategroup", "directmessage", "mpdm"}:
            return name.strip()
    try:
        async with asyncio.timeout(2):
            payload = _ensure_ok(await _call_slack_api(slack_client, "conversations.info", channel=turn.channel_id))
    except (SlackStreamError, TimeoutError):
        # Channel metadata is optional and Slack may deny access to it.
        return None
    channel = payload.get("channel")
    if isinstance(channel, Mapping) and channel.get("id") == turn.channel_id and not channel.get("is_mpim"):
        name = channel.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return None


async def _assistant_context_ref(
    *,
    slack_client: Any,
    turn: SlackTurn,
    context: SlackAssistantContext,
) -> dict[str, Any] | None:
    active_channel_id = _validated_slack_metadata_string(context.channel_id, "assistant_context.channel_id")
    thread_channel_id = _validated_slack_metadata_string(turn.channel_id, "channel_id")
    thread_ts = _validated_slack_metadata_string(turn.thread_ts, "thread_ts")
    thread_message_ts = _validated_slack_metadata_string(turn.message_ts, "message_ts")
    team_id = _validated_slack_metadata_string(context.team_id or turn.team_id, "assistant_context.team_id")
    enterprise_id = _validated_slack_metadata_string(
        context.enterprise_id or turn.enterprise_id,
        "assistant_context.enterprise_id",
        required=False,
    )
    try:
        response = await _call_slack_api(slack_client, "conversations.info", channel=active_channel_id)
        payload = _ensure_ok(response)
    except SlackStreamError as exc:
        slack_error = str(exc)
        slack_error_code = _slack_error_code(slack_error)
        if slack_error_code not in _SLACK_ASSISTANT_CONTEXT_INACCESSIBLE_ERRORS:
            logger.exception(
                "Slack assistant active context lookup failed unexpectedly",
                event="slack_assistant_context_lookup_failed",
                data={
                    "team_id": turn.team_id,
                    "thread_channel_id": turn.channel_id,
                    "active_channel_id": active_channel_id,
                    "slack_error": slack_error,
                    "slack_error_code": slack_error_code,
                },
            )
            raise
        logger.info(
            "Slack assistant active context is not accessible to the installed bot",
            event="slack_assistant_context_inaccessible",
            data={
                "team_id": turn.team_id,
                "thread_channel_id": turn.channel_id,
                "active_channel_id": active_channel_id,
                "reason": slack_error_code,
                "slack_error": slack_error,
                "slack_error_code": slack_error_code,
            },
        )
        return None

    channel = payload.get("channel")
    if not isinstance(channel, Mapping):
        logger.info(
            "Slack conversations.info response omitted active context channel metadata",
            event="slack_assistant_context_missing_channel",
            data={
                "team_id": turn.team_id,
                "thread_channel_id": turn.channel_id,
                "active_channel_id": active_channel_id,
            },
        )
        return None

    response_channel_id = _validated_slack_metadata_string(
        _slack_mapping_string(channel, "id") or active_channel_id,
        "assistant_context.response_channel_id",
    )
    if response_channel_id != active_channel_id:
        logger.info(
            "Slack conversations.info returned a different active context channel id",
            event="slack_assistant_context_channel_mismatch",
            data={
                "team_id": turn.team_id,
                "thread_channel_id": turn.channel_id,
                "active_channel_id": active_channel_id,
                "response_channel_id": response_channel_id,
            },
        )
        return None

    channel_type = _slack_assistant_context_ref_type(response_channel_id, channel)
    channel_name = _validated_slack_metadata_string(
        _slack_mapping_string(channel, "name"),
        "assistant_context.channel_name",
        required=False,
    )
    metadata = {
        "team_id": team_id,
        "enterprise_id": enterprise_id,
        "conversation_id": response_channel_id,
        "conversation_type": channel_type,
        "assistant_thread_channel_id": thread_channel_id,
        "assistant_thread_ts": thread_ts,
        "assistant_thread_message_ts": thread_message_ts,
        "source": _SLACK_ASSISTANT_CONTEXT_REF_SOURCE,
        "access_checked": True,
    }
    if channel_name:
        metadata["channel_name"] = channel_name

    return {
        "ref_system": "slack",
        "ref_type": channel_type,
        "ref_id": response_channel_id,
        "relationship": _SLACK_ASSISTANT_CONTEXT_REF_RELATIONSHIP,
        "label": channel_name or response_channel_id,
        "metadata": {key: value for key, value in metadata.items() if value is not None},
    }


def _assistant_context_from_binding(binding: Any) -> SlackAssistantContext | None:
    metadata = getattr(binding, "extra_metadata", None)
    if not isinstance(metadata, Mapping):
        return None
    raw_context = metadata.get(_SLACK_ASSISTANT_CONTEXT_METADATA_KEY)
    return SlackAssistantContext.from_mapping(raw_context if isinstance(raw_context, Mapping) else None)


def _with_assistant_context(
    turn: SlackTurn,
    *,
    context: SlackAssistantContext,
    context_ref: dict[str, Any],
) -> SlackTurn:
    origin_metadata = dict(turn.origin_metadata)
    origin_metadata[_SLACK_ASSISTANT_CONTEXT_METADATA_KEY] = context.to_metadata()
    return replace(
        turn,
        assistant_context=context,
        assistant_context_candidate=None,
        origin_metadata=origin_metadata,
        context_refs=_replace_assistant_context_refs(turn.context_refs, context_ref),
    )


def _without_assistant_context(
    turn: SlackTurn,
    *,
    cleared_context: SlackAssistantContext,
    reason: str,
) -> SlackTurn:
    origin_metadata = dict(turn.origin_metadata)
    origin_metadata.pop(_SLACK_ASSISTANT_CONTEXT_METADATA_KEY, None)
    logger.info(
        "Slack assistant active context cleared",
        event="slack_assistant_context_cleared",
        data={
            "team_id": turn.team_id,
            "thread_channel_id": turn.channel_id,
            "thread_ts": turn.thread_ts,
            "active_channel_id": cleared_context.channel_id,
            "reason": reason,
        },
    )
    return replace(
        turn,
        assistant_context=None,
        assistant_context_candidate=None,
        origin_metadata=origin_metadata,
        context_refs=_replace_assistant_context_refs(turn.context_refs, None),
    )


def _replace_assistant_context_refs(
    context_refs: Sequence[Mapping[str, Any]],
    context_ref: dict[str, Any] | None,
) -> list[dict[str, Any]]:
    refs = [
        dict(ref)
        for ref in context_refs
        if not (
            ref.get("ref_system") == "slack"
            and ref.get("relationship") == _SLACK_ASSISTANT_CONTEXT_REF_RELATIONSHIP
            and isinstance(ref.get("metadata"), Mapping)
            and ref["metadata"].get("source") == _SLACK_ASSISTANT_CONTEXT_REF_SOURCE
        )
    ]
    if context_ref is not None:
        refs.append(dict(context_ref))
    return refs


def _slack_assistant_context_ref_type(channel_id: str, channel: Mapping[str, Any]) -> str:
    if bool(channel.get("is_im")) or channel_id.startswith("D"):
        return "direct_message"
    if bool(channel.get("is_mpim")) or bool(channel.get("is_group")) or bool(channel.get("is_private")):
        return "private_channel"
    if channel_id.startswith("G"):
        return "private_channel"
    if bool(channel.get("is_channel")) or channel_id.startswith("C"):
        return "public_channel"
    return "channel"


def _slack_mapping_string(mapping: Mapping[str, Any], key: str) -> str | None:
    value = mapping.get(key)
    if isinstance(value, str) and value:
        return value
    if isinstance(value, int):
        return str(value)
    return None


def _slack_error_code(error: str) -> str:
    _, separator, suffix = error.rpartition(":")
    return suffix.strip() if separator else error


def _thread_binding_metadata(turn: SlackTurn, origin: _ValidatedSlackOrigin) -> dict[str, Any]:
    metadata: dict[str, Any] = {"origin_id": origin.origin_id, "route": origin.route}
    if turn.assistant_context is not None:
        metadata[_SLACK_ASSISTANT_CONTEXT_METADATA_KEY] = turn.assistant_context.to_metadata()
    return metadata


def _binding_route(binding: Any) -> SlackRoute:
    """Return the thread binding's original Slack route, defaulting to ``app_mention``.

    The route is persisted in the binding's ``extra_metadata`` when the thread is claimed;
    a missing or unrecognized value falls back to ``app_mention`` so the re-run still has a
    supported route.
    """
    metadata = getattr(binding, "extra_metadata", None)
    route = metadata.get("route") if isinstance(metadata, dict) else None
    if route in _SLACK_ROUTES:
        return cast(SlackRoute, route)
    return "app_mention"


def _regenerate_turn(
    *,
    target: SlackRegenerateRequest,
    text: str,
    user_id: str | None,
    message_id: str,
    route: SlackRoute,
) -> SlackTurn:
    """Rebuild a SlackTurn for the regenerate re-run from the thread binding and stored text.

    The user message text is replayed verbatim from the persisted user part; ``message_id``
    is the effective re-run id (the same value passed as ``message_id_override``), so the
    turn carries a single source of truth for the persisted part rather than the original.
    ``route`` is the binding's original route so the re-run's session/origin metadata does
    not drift away from how the thread was created.
    """
    origin_id = slack_origin_id(
        team_id=target.team_id,
        channel_id=target.channel_id,
        thread_ts=target.thread_ts,
    )
    origin_metadata: dict[str, Any] = {
        "source": "slack",
        "route": route,
        "team_id": target.team_id,
        "channel_id": target.channel_id,
        "thread_ts": target.thread_ts,
        "message_ts": target.thread_ts,
    }
    if user_id:
        origin_metadata["user_id"] = user_id
    return SlackTurn(
        route=route,
        team_id=target.team_id,
        channel_id=target.channel_id,
        thread_ts=target.thread_ts,
        message_ts=target.thread_ts,
        event_ts=target.thread_ts,
        text=text,
        message_id=message_id,
        origin_id=origin_id,
        origin_metadata=origin_metadata,
        context_refs=[],
        raw_event={},
        raw_payload={},
        user_id=user_id,
    )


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
    assistant_context = _validated_slack_assistant_context_metadata(turn.assistant_context, team_id=team_id)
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
    if assistant_context is not None:
        metadata[_SLACK_ASSISTANT_CONTEXT_METADATA_KEY] = assistant_context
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


def _validated_slack_assistant_context_metadata(
    context: SlackAssistantContext | None,
    *,
    team_id: str,
) -> dict[str, Any] | None:
    if context is None:
        return None
    channel_id = _validated_slack_metadata_string(context.channel_id, "assistant_context.channel_id")
    context_team_id = _validated_slack_metadata_string(
        context.team_id,
        "assistant_context.team_id",
        required=False,
    )
    if context_team_id is not None and context_team_id != team_id:
        raise ValueError("Slack turn assistant_context.team_id does not match team_id")
    enterprise_id = _validated_slack_metadata_string(
        context.enterprise_id,
        "assistant_context.enterprise_id",
        required=False,
    )
    return {
        key: value
        for key, value in {
            "channel_id": channel_id,
            "team_id": context_team_id or team_id,
            "enterprise_id": enterprise_id,
        }.items()
        if value is not None
    }


def _validated_slack_route(route: str) -> SlackRoute:
    if route not in _SLACK_ROUTES:
        raise ValueError("Slack turn route is not supported")
    return cast(SlackRoute, route)


@overload
def _validated_slack_metadata_string(value: Any, field_name: str, *, required: Literal[True] = True) -> str: ...


@overload
def _validated_slack_metadata_string(value: Any, field_name: str, *, required: Literal[False]) -> str | None: ...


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
