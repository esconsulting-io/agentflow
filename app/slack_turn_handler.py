"""Tenant-aware Slack turn handler wiring Socket Mode to AgentFlow runtime."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast, get_args

import httpx

from app.slack_runtime import AgentFlowSlackRuntimeService
from config.settings import settings
from framework.logging.enhanced_logger import get_logger
from framework.services.agent_chat_runtime import resolve_agent_db_id_by_name_or_id
from framework.services.conversation_service import ConversationService
from framework.services.slack_integration_service import (
    SlackIntegrationService,
    get_slack_integration_service,
)
from framework.slack.agent_bridge import SLACK_CONVERSATION_ORIGIN_TYPE, SlackAgentBridge
from framework.slack.events import SlackRoute, SlackTurn, regenerate_message_id, slack_origin_id
from framework.slack.file_ingest import SlackFileIngestError, ingest_slack_file
from framework.slack.interactive import (
    INTERRUPTED_NOTICE_TEXT,
    REGENERATE_ALREADY_UPDATED_TEXT,
    REGENERATING_NOTICE_TEXT,
    SlackRegenerateAction,
    SlackRegenerateRequest,
    build_interrupted_notice_blocks,
    build_regenerating_notice_blocks,
)
from framework.slack.stream_sink import (
    post_slack_blocks_message,
    post_slack_message,
    update_slack_blocks_message,
)

logger = get_logger()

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


@dataclass(frozen=True)
class _ResolvedTurnContext:
    """Installation/user resolution shared by the turn and regenerate paths.

    ``slack_client``/``bot_token`` are always present (the installation gate passed).
    ``auth0_user_id`` is ``None`` when the Slack user is not linked to an AgentFlow user;
    each caller maps that to its own distinct unmapped-user notice.
    """

    slack_client: Any
    bot_token: str
    auth0_user_id: str | None
    email: str | None
    display_name: str | None

    @property
    def is_mapped(self) -> bool:
        return self.auth0_user_id is not None


class SlackAgentTurnHandler:
    """Resolve Slack installation/user state, ingest files, and run an AgentFlow turn."""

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

    async def _resolve_turn_context(
        self,
        *,
        slack_team_id: str,
        slack_user_id: str | None,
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
        user_link = None
        if slack_user_id:
            user_link = await self._integration_service.find_user_link_by_slack_user(
                tenant_id=self._tenant_id,
                slack_team_id=slack_team_id,
                slack_user_id=slack_user_id,
            )
        return _ResolvedTurnContext(
            slack_client=slack_client,
            bot_token=tokens.bot_token,
            auth0_user_id=str(user_link.auth0_user_id) if user_link is not None else None,
            email=user_link.email if user_link is not None and isinstance(user_link.email, str) else None,
            display_name=(
                user_link.display_name if user_link is not None and isinstance(user_link.display_name, str) else None
            ),
        )

    def _build_runtime(self, context: _ResolvedTurnContext) -> AgentFlowSlackRuntimeService:
        return AgentFlowSlackRuntimeService(
            tenant_id=self._tenant_id,
            auth0_user_id=_require_mapped(context.auth0_user_id),
            email=context.email,
            name=context.display_name,
        )

    async def _grant_thread_editor(self, *, conversation_id: str, auth0_user_id: str) -> None:
        """Grant the resolved user thread-editor access (shared turn/regenerate parity)."""
        await ConversationService.upsert_grant(
            conversation_id=conversation_id,
            grantee_type="user",
            grantee_id=auth0_user_id,
            access_level="editor",
            grant_source=SLACK_THREAD_GRANT_SOURCE,
            granted_by_user_id=auth0_user_id,
        )

    async def handle_turn(self, turn: SlackTurn) -> None:
        context = await self._resolve_turn_context(slack_team_id=turn.team_id, slack_user_id=turn.user_id)
        if not context.is_mapped:
            await post_slack_message(
                context.slack_client,
                channel_id=turn.channel_id,
                thread_ts=turn.thread_ts,
                text=UNMAPPED_SLACK_USER_MESSAGE,
            )
            return
        auth0_user_id = _require_mapped(context.auth0_user_id)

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
            await self._grant_thread_editor(conversation_id=conversation_id, auth0_user_id=auth0_user_id)

        try:
            attachment_ids = await self._ingest_files(
                turn,
                auth0_user_id=auth0_user_id,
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

        runtime = self._build_runtime(context)
        await SlackAgentBridge(
            runtime_service=runtime,
            slack_client=context.slack_client,
            agent_ref=self._agent_ref,
        ).handle_turn(turn, attachment_ids=attachment_ids, conversation_id=conversation_id)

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
            await self._notice_failure(context.slack_client, action, UNMAPPED_SLACK_USER_MESSAGE)
            return
        auth0_user_id = _require_mapped(context.auth0_user_id)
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
                auth0_user_id=auth0_user_id,
                text=target_part.content,
            )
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
        auth0_user_id: str,
        text: str,
    ) -> None:
        await self._grant_thread_editor(conversation_id=conversation_id, auth0_user_id=auth0_user_id)
        runtime = self._build_runtime(context)
        # The override is the single source of truth for the re-run's persisted user-part
        # id: it is set on the turn and passed as the message_id_override so the failure
        # notice's Regenerate button chains to the live part, not the replaced original.
        effective_message_id = regenerate_message_id(
            team_id=target.team_id,
            channel_id=target.channel_id,
            user_part_id=target.user_part_id,
        )
        turn = _regenerate_turn(
            target=target,
            text=text,
            user_id=action.clicked_by_user_id,
            message_id=effective_message_id,
            route=_binding_route(binding),
        )
        await SlackAgentBridge(
            runtime_service=runtime,
            slack_client=context.slack_client,
            agent_ref=self._agent_ref,
        ).handle_turn(
            turn,
            conversation_id=conversation_id,
            message_id_override=effective_message_id,
            regenerate_after_user_part_id=target.user_part_id,
        )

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


def _require_mapped(auth0_user_id: str | None) -> str:
    if auth0_user_id is None:
        raise ValueError("Slack turn context is not mapped to an AgentFlow user")
    return auth0_user_id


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
