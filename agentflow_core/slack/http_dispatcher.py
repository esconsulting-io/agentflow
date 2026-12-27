"""HTTP Events API dispatcher for the Slack Agent integration."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Iterator
import contextlib
from functools import lru_cache
from typing import Any
import uuid

from slack_sdk.web.async_client import AsyncWebClient
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.config.settings import settings
from agentflow_core.database.connection import get_current_tenant, tenant_context, validate_tenant_name
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.outbox_service import enqueue_outbox, register_outbox_handler
from agentflow_core.security.redaction import redact_value
from agentflow_core.slack import turn_job
from agentflow_core.slack.actions import SlackMessageAction, normalize_registered_action, normalize_view_action
from agentflow_core.slack.commands import SlackCommand
from agentflow_core.slack.events import SlackTurn, normalize_slack_event
from agentflow_core.slack.http_events import (
    event_callback_team_id,
    event_callback_type,
    interactivity_team_id,
)
from agentflow_core.slack.interactive import SlackRegenerateAction, normalize_regenerate_action
from agentflow_core.slack.slack_integration_service import (
    DEFAULT_SLACK_BOT_ID,
    HANDLER_SLACK_EVENT_CALLBACK,
    SlackIntegrationService,
    get_slack_integration_service,
)
from agentflow_core.slack.stream_sink import _call_slack_api, _ensure_ok
from agentflow_core.slack.tenant_config import configured_slack_tenants
from agentflow_core.slack.turn_job import SlackTurnJob
from agentflow_core.slack.views import SLACK_INLINE_RESPONSE_SECONDS, normalize_view_submission
from agentflow_core.utils.startup_slot import StartupSlot

logger = get_logger()


HANDLER_SLACK_INTERACTIVITY = "slack_interactivity"
SlackTurnHandlerFactory = Callable[..., Any]
slack_turn_handler_factory_slot: StartupSlot[SlackTurnHandlerFactory] = StartupSlot(
    missing="Slack turn handler factory is not registered."
)


def register_slack_turn_handler_factory(factory: SlackTurnHandlerFactory) -> None:
    """Register the app-owned turn-handler factory used by callback processing."""
    slack_turn_handler_factory_slot.set(factory)


@contextlib.contextmanager
def slack_turn_handler_factory_for_testing(factory: SlackTurnHandlerFactory) -> Iterator[None]:
    """Route turns and actions to ``factory`` inside the block, then restore the registered factory."""
    with slack_turn_handler_factory_slot.override(factory):
        yield


class SlackHttpDispatcher:
    """Route signed Slack HTTP callbacks to the tenant that installed the workspace."""

    def __init__(self, *, integration_service: SlackIntegrationService | None = None) -> None:
        self._integration_service = integration_service or get_slack_integration_service()
        self._team_tenant_cache: dict[str, str] = {}

    async def enqueue_event_callback(self, payload: dict[str, Any], tenant_id: str | None = None) -> None:
        validated = await self._validated_event_callback(payload, tenant_id=tenant_id)
        if validated is None:
            return
        _, resolved_tenant_id = validated

        await _enqueue_slack_callback(
            HANDLER_SLACK_EVENT_CALLBACK,
            tenant_id=resolved_tenant_id,
            bot_id=self._integration_service.bot_id,
            payload=payload,
        )

    async def dispatch_peer_reply(self, pointer: dict[str, Any], tenant_id: str) -> None:
        """Read the delivered reply with the recipient's own access before entering normal Slack admission."""
        team = pointer["team_id"]
        channel = pointer["channel"]
        thread = pointer["thread_ts"]
        ts = pointer["ts"]
        service = self._integration_service
        await service.require_enabled_installation(tenant_id=tenant_id, slack_team_id=team)
        tokens = await service.get_installation_tokens(tenant_id=tenant_id, slack_team_id=team)
        page = _ensure_ok(
            await _call_slack_api(
                _slack_client_factory(tokens.bot_token),
                "conversations.replies",
                channel=channel,
                ts=thread,
                oldest=ts,
                inclusive=True,
                limit=2,
            )
        )
        for message in page["messages"]:
            if message.get("ts") != ts or message.get("thread_ts") != thread or not message.get("bot_id"):
                continue
            text = message.get("text") or "\n".join(
                block["text"] for block in message.get("blocks", []) if block.get("type") == "markdown"
            )
            event = {
                **message,
                "type": "message",
                "channel": channel,
                "channel_type": pointer["channel_type"] or ("group" if channel.startswith("G") else "channel"),
                "text": text,
            }
            await self.dispatch_event_callback(
                {"team_id": team, "event_id": pointer["event_id"], "event": event}, tenant_id
            )
            return
        logger.info(
            "Completed reply unavailable to Slack peer", event="slack_peer_reply_unavailable", data={"message_ts": ts}
        )

    async def dispatch_event_callback(self, payload: dict[str, Any], tenant_id: str | None = None) -> None:
        validated = await self._validated_event_callback(payload, tenant_id=tenant_id)
        if validated is None:
            return
        turn, resolved_tenant_id = validated

        await self.dispatch_turn(
            tenant_id=resolved_tenant_id,
            turn=turn,
            slack_event_type=event_callback_type(payload) or turn.route,
            receipt_payload=payload,
            installation_verified=True,
        )

    async def dispatch_command(self, payload: dict[str, Any], tenant_id: str) -> None:
        command = SlackCommand.model_validate(payload)
        bot = await self._integration_service.require_bot(tenant_id=tenant_id)
        if command.command not in bot.commands:
            raise ValueError("Slack command is no longer configured for this bot.")
        await self.dispatch_turn(
            tenant_id=tenant_id,
            turn=command.to_turn(),
            slack_event_type="slash_command",
            receipt_payload=payload,
        )

    async def enqueue_interactivity(self, payload: dict[str, Any], tenant_id: str | None = None) -> None:
        validated = await self._validated_interactivity(payload, tenant_id=tenant_id)
        if validated is None:
            return
        _, resolved_tenant_id = validated

        await _enqueue_slack_callback(
            HANDLER_SLACK_INTERACTIVITY,
            tenant_id=resolved_tenant_id,
            bot_id=self._integration_service.bot_id,
            payload=payload,
        )

    async def dispatch_interactivity(self, payload: dict[str, Any], tenant_id: str | None = None) -> None:
        validated = await self._validated_interactivity(payload, tenant_id=tenant_id)
        if validated is None:
            return
        action, resolved_tenant_id = validated

        if isinstance(action, SlackMessageAction):
            async with tenant_context(resolved_tenant_id):
                handler = _build_turn_handler(resolved_tenant_id, self._integration_service)
                await handler.handle_action(action)
        else:
            await self.dispatch_regenerate_action(tenant_id=resolved_tenant_id, action=action)

    async def respond_interactivity(
        self, payload: dict[str, Any], tenant_id: str | None = None
    ) -> dict[str, Any] | None:
        """Answer a view button or modal submission inline; ``None`` means the payload belongs on the durable queue.

        Slack's ``trigger_id`` and ``view_submission`` response both close after 3 seconds, so these never wait on a
        queued job. The returned mapping is Slack's acknowledgement body (empty for a plain acknowledgement).
        """
        opened = normalize_view_action(payload)
        submitted = None if opened is not None else normalize_view_submission(payload)
        if opened is not None:
            action, trigger_id, submission = opened[0], opened[1], None
        elif submitted is not None:
            submission, action = submitted
            trigger_id = ""
        else:
            return None
        slack_team_id = interactivity_team_id(payload)
        if slack_team_id is None or action.team_id != slack_team_id:
            logger.warning(
                "Ignoring inline Slack interaction with mismatched team identity",
                event="slack_http_inline_team_mismatch",
                data={"payload_team_id": slack_team_id, "action_team_id": action.team_id},
            )
            return {}
        async with asyncio.timeout(SLACK_INLINE_RESPONSE_SECONDS):
            resolved_tenant_id = await self._resolve_tenant_id(
                slack_team_id, tenant_id=tenant_id, api_app_id=_api_app_id(payload)
            )
            if resolved_tenant_id is None:
                logger.warning(
                    "Ignoring inline Slack interaction for uninstalled workspace",
                    event="slack_http_inline_installation_not_found",
                    data={"slack_team_id": slack_team_id, "tenant_id": tenant_id},
                )
                return {}
            async with tenant_context(resolved_tenant_id):
                handler = _build_turn_handler(resolved_tenant_id, self._integration_service)
                if submission is not None:
                    return await handler.handle_view_submission(submission, action)
                await handler.open_action_view(action, trigger_id=trigger_id)
                return {}

    async def _validated_event_callback(
        self,
        payload: dict[str, Any],
        *,
        tenant_id: str | None,
    ) -> tuple[SlackTurn, str] | None:
        slack_team_id = event_callback_team_id(payload)
        if slack_team_id is None:
            logger.warning("Ignoring Slack event callback without team_id", event="slack_http_missing_team")
            return

        turn = normalize_slack_event(payload)
        if turn is None:
            return
        if turn.team_id != slack_team_id:
            logger.warning(
                "Ignoring Slack event callback with mismatched team identity",
                event="slack_http_team_mismatch",
                data={"payload_team_id": slack_team_id, "turn_team_id": turn.team_id},
            )
            return
        if turn.event_id is None:
            logger.warning(
                "Ignoring Slack event callback without event_id",
                event="slack_http_missing_event_id",
                data={"slack_team_id": slack_team_id, "route": turn.route},
            )
            return

        resolved_tenant_id = await self._resolve_tenant_id(
            slack_team_id, tenant_id=tenant_id, api_app_id=_api_app_id(payload)
        )
        if resolved_tenant_id is None:
            logger.warning(
                "Ignoring Slack event callback for uninstalled workspace",
                event="slack_http_installation_not_found",
                data={"slack_team_id": slack_team_id, "event_id": turn.event_id, "tenant_id": tenant_id},
            )
            return

        if turn.route == "message.thread":
            if turn.thread_ts is None:
                raise ValueError("Slack thread timestamp is required.")
            binding = await self._integration_service.get_thread_binding(
                tenant_id=resolved_tenant_id,
                slack_team_id=turn.team_id,
                slack_channel_id=turn.channel_id,
                slack_thread_ts=turn.thread_ts,
            )
            if binding is None:
                return

        if turn.route == "app_mention":
            bot = await self._integration_service.require_bot(tenant_id=resolved_tenant_id)
            if "app_mentions:read" not in bot.bot_scopes:
                return

        return turn, resolved_tenant_id

    async def _validated_interactivity(
        self,
        payload: dict[str, Any],
        *,
        tenant_id: str | None,
    ) -> tuple[SlackRegenerateAction | SlackMessageAction, str] | None:
        slack_team_id = interactivity_team_id(payload)
        if slack_team_id is None:
            logger.warning(
                "Ignoring Slack interactivity payload without team.id",
                event="slack_http_action_missing_team",
            )
            return

        action = normalize_regenerate_action(payload) or normalize_registered_action(payload)
        if action is None:
            return
        action_team = action.team_id if isinstance(action, SlackMessageAction) else action.target.team_id
        if action_team != slack_team_id:
            logger.warning(
                "Ignoring Slack interactivity payload with mismatched team identity",
                event="slack_http_action_team_mismatch",
                data={"payload_team_id": slack_team_id, "target_team_id": action_team},
            )
            return

        resolved_tenant_id = await self._resolve_tenant_id(
            slack_team_id, tenant_id=tenant_id, api_app_id=_api_app_id(payload)
        )
        if resolved_tenant_id is None:
            logger.warning(
                "Ignoring Slack interactivity payload for uninstalled workspace",
                event="slack_http_action_installation_not_found",
                data={"slack_team_id": slack_team_id, "tenant_id": tenant_id},
            )
            return

        return action, resolved_tenant_id

    async def dispatch_turn(
        self,
        *,
        tenant_id: str,
        turn: SlackTurn,
        slack_event_type: str | None = None,
        receipt_payload: dict[str, Any] | None = None,
        installation_verified: bool = False,
    ) -> None:
        """Process a normalized Slack turn inside one tenant boundary."""
        tenant = validate_tenant_name(tenant_id)
        async with tenant_context(tenant):
            api_app_id = _api_app_id(receipt_payload or turn.raw_payload)
            if not installation_verified and not await self._tenant_has_installation(
                tenant_id=tenant,
                slack_team_id=turn.team_id,
                api_app_id=api_app_id,
            ):
                logger.warning(
                    "Ignoring Slack turn for a workspace that is not installed in the tenant",
                    event="slack_tenant_installation_not_found",
                    data={
                        "tenant_id": tenant,
                        "slack_team_id": turn.team_id,
                        "event_id": turn.event_id,
                        "api_app_id": api_app_id,
                    },
                )
                return
            await self._process_turn(
                tenant_id=tenant,
                turn=turn,
                slack_event_type=slack_event_type,
                receipt_payload=receipt_payload,
            )

    async def dispatch_regenerate_action(self, *, tenant_id: str, action: SlackRegenerateAction) -> None:
        """Process a normalized Slack interactivity action inside one tenant boundary."""
        tenant = validate_tenant_name(tenant_id)
        async with tenant_context(tenant):
            if not await self._tenant_has_installation(
                tenant_id=tenant,
                slack_team_id=action.target.team_id,
                api_app_id=None,
            ):
                logger.warning(
                    "Ignoring Slack interactivity action for a workspace that is not installed in the tenant",
                    event="slack_tenant_action_installation_not_found",
                    data={"tenant_id": tenant, "slack_team_id": action.target.team_id},
                )
                return
            handler = _build_turn_handler(tenant, self._integration_service)
            await handler.handle_regenerate(action)

    async def _process_turn(
        self,
        *,
        tenant_id: str,
        turn: SlackTurn,
        slack_event_type: str | None,
        receipt_payload: dict[str, Any] | None,
    ) -> None:
        _, should_process = await self._integration_service.record_event_receipt(
            tenant_id=tenant_id,
            slack_team_id=turn.team_id,
            slack_event_id=turn.event_id or "",
            slack_event_type=slack_event_type or turn.route,
            payload=redact_value(receipt_payload or turn.origin_metadata),
        )
        if not should_process:
            return

        await self._integration_service.mark_event_receipt(
            tenant_id=tenant_id,
            slack_team_id=turn.team_id,
            slack_event_id=turn.event_id or "",
            processing_status="processing",
        )
        try:
            handler = _build_turn_handler(tenant_id, self._integration_service)
            await handler.handle_turn(turn)
        except Exception as exc:
            await self._integration_service.mark_event_receipt(
                tenant_id=tenant_id,
                slack_team_id=turn.team_id,
                slack_event_id=turn.event_id or "",
                processing_status="failed",
                error_info=redact_value({"error": str(exc), "type": type(exc).__name__}),
            )
            raise
        await self._integration_service.mark_event_receipt(
            tenant_id=tenant_id,
            slack_team_id=turn.team_id,
            slack_event_id=turn.event_id or "",
            processing_status="processed",
        )

    async def _tenant_has_installation(self, *, tenant_id: str, slack_team_id: str, api_app_id: str | None) -> bool:
        installation = await self._integration_service.get_installation(
            tenant_id=tenant_id,
            slack_team_id=slack_team_id,
        )
        if installation is None:
            return False
        stored_app_id = getattr(installation, "app_id", None)
        if isinstance(stored_app_id, str) and stored_app_id and api_app_id and stored_app_id != api_app_id:
            logger.warning(
                "Ignoring Slack payload for mismatched app id",
                event="slack_tenant_app_id_mismatch",
                data={"tenant_id": tenant_id, "slack_team_id": slack_team_id, "api_app_id": api_app_id},
            )
            return False
        return True

    async def _resolve_tenant_id(
        self, slack_team_id: str, *, tenant_id: str | None = None, api_app_id: str | None = None
    ) -> str | None:
        if tenant_id is not None:
            installation = await self._integration_service.get_installation(
                tenant_id=tenant_id,
                slack_team_id=slack_team_id,
            )
            if installation is not None and (api_app_id is None or str(installation.app_id) == api_app_id):
                self._team_tenant_cache[slack_team_id] = tenant_id
                return tenant_id
            if self._team_tenant_cache.get(slack_team_id) == tenant_id:
                self._team_tenant_cache.pop(slack_team_id, None)
            return None
        cached_tenant_id = self._team_tenant_cache.get(slack_team_id)
        if cached_tenant_id is not None:
            installation = await self._integration_service.get_installation(
                tenant_id=cached_tenant_id,
                slack_team_id=slack_team_id,
            )
            if installation is not None and (api_app_id is None or str(installation.app_id) == api_app_id):
                return cached_tenant_id
            self._team_tenant_cache.pop(slack_team_id, None)
        for tenant_id in configured_slack_event_tenants():
            installation = await self._integration_service.get_installation(
                tenant_id=tenant_id,
                slack_team_id=slack_team_id,
            )
            if installation is not None and (api_app_id is None or str(installation.app_id) == api_app_id):
                self._team_tenant_cache[slack_team_id] = tenant_id
                return tenant_id
        return None


def configured_slack_event_tenants() -> list[str]:
    """Return the tenant DBs this process is allowed to scan for Slack installs."""
    return configured_slack_tenants(explicit_tenants=settings.SLACK_EVENT_TENANTS)


def _slack_client_factory(bot_token: str):
    return AsyncWebClient(token=bot_token)


def _build_turn_handler(tenant_id: str, integration_service: SlackIntegrationService):
    return slack_turn_handler_factory_slot.get()(
        tenant_id=tenant_id,
        slack_client_factory=_slack_client_factory,
        integration_service=integration_service,
    )


def _api_app_id(payload: dict[str, Any] | Any) -> str | None:
    if not isinstance(payload, dict):
        return None
    value = payload.get("api_app_id")
    return value if isinstance(value, str) and value else None


async def _enqueue_slack_callback(
    handler_name: str, *, tenant_id: str, bot_id: uuid.UUID, payload: dict[str, Any]
) -> None:
    async with tenant_context(tenant_id):
        await enqueue_outbox(
            handler_name,
            {
                "tenant_id": tenant_id,
                "bot_id": str(bot_id),
                "payload": {
                    key: value
                    for key, value in payload.items()
                    if key not in {"token", "response_url", "response_urls"}
                },
            },
        )


def _outbox_payload(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("Slack outbox payload must be an object.")
    return value


def _outbox_tenant_id(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("Slack outbox tenant_id must be a non-empty string.")
    tenant_id = validate_tenant_name(value)
    # The handler queues the turn in the worker's outbox session, which belongs to the worker's tenant.
    if tenant_id != get_current_tenant():
        raise ValueError("Slack outbox tenant_id must match the outbox worker's tenant.")
    return tenant_id


async def _handle_slack_event_callback_outbox(payload: dict[str, Any], *, session: AsyncSession) -> None:

    tenant_id = _outbox_tenant_id(payload.get("tenant_id"))
    event_payload = _outbox_payload(payload.get("payload"))
    async with tenant_context(tenant_id):
        await turn_job.queue_slack_turn(
            tenant_id=tenant_id,
            request=SlackTurnJob(
                bot_id=uuid.UUID(payload["bot_id"]),
                kind="peer" if payload.get("peer") is True else "event",
                payload=event_payload,
            ),
            delivery_id=event_payload["event_id"],
            session=session,
        )


async def _handle_slack_interactivity_outbox(payload: dict[str, Any], *, session: AsyncSession) -> None:

    tenant_id = _outbox_tenant_id(payload.get("tenant_id"))
    interactivity_payload = _outbox_payload(payload.get("payload"))
    async with tenant_context(tenant_id):
        action = normalize_regenerate_action(interactivity_payload) or normalize_registered_action(
            interactivity_payload
        )
        if action is None:
            return
        await turn_job.queue_slack_turn(
            tenant_id=tenant_id,
            request=SlackTurnJob(
                bot_id=uuid.UUID(payload["bot_id"]), kind="interactivity", payload=interactivity_payload
            ),
            delivery_id=(
                action.delivery_id
                if isinstance(action, SlackMessageAction)
                else f"{action.target.user_part_id}:{action.notice_message_ts}:{action.clicked_by_user_id}"
            ),
            session=session,
        )


register_outbox_handler(HANDLER_SLACK_EVENT_CALLBACK, _handle_slack_event_callback_outbox)
register_outbox_handler(HANDLER_SLACK_INTERACTIVITY, _handle_slack_interactivity_outbox)


@lru_cache(maxsize=256)
def get_slack_http_dispatcher(bot_id: uuid.UUID = DEFAULT_SLACK_BOT_ID) -> SlackHttpDispatcher:
    return SlackHttpDispatcher(integration_service=get_slack_integration_service(bot_id))
