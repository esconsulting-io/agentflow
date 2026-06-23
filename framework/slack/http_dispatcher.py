"""HTTP Events API dispatcher for the Slack Agent integration."""

from __future__ import annotations

from collections.abc import Callable
from functools import cache
import os
import re
from typing import Any
from urllib.parse import urlparse

from config.settings import settings
from framework.database.connection import get_initialized_tenants, tenant_context, validate_tenant_name
from framework.logging.enhanced_logger import get_logger
from framework.security.redaction import redact_value
from framework.services.outbox_service import enqueue_outbox, register_outbox_handler
from framework.services.slack_integration_service import SlackIntegrationService, get_slack_integration_service
from framework.slack.events import SlackTurn, normalize_slack_event
from framework.slack.http_events import (
    event_callback_team_id,
    event_callback_type,
    interactivity_team_id,
)
from framework.slack.interactive import normalize_regenerate_action

logger = get_logger()

HANDLER_SLACK_EVENT_CALLBACK = "slack_event_callback"
HANDLER_SLACK_INTERACTIVITY = "slack_interactivity"
SlackTurnHandlerFactory = Callable[..., Any]
_turn_handler_factory: SlackTurnHandlerFactory | None = None


def register_slack_turn_handler_factory(factory: SlackTurnHandlerFactory) -> None:
    """Register the app-owned turn-handler factory used by callback processing."""
    global _turn_handler_factory
    _turn_handler_factory = factory


class SlackHttpDispatcher:
    """Route signed Slack HTTP callbacks to the tenant that installed the workspace."""

    def __init__(self, *, integration_service: SlackIntegrationService | None = None) -> None:
        self._integration_service = integration_service or get_slack_integration_service()
        self._team_tenant_cache: dict[str, str] = {}

    async def enqueue_event_callback(self, payload: dict[str, Any], tenant_id: str | None = None) -> None:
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

        resolved_tenant_id = await self._resolve_tenant_id(slack_team_id, tenant_id=tenant_id)
        if resolved_tenant_id is None:
            logger.warning(
                "Ignoring Slack event callback for uninstalled workspace",
                event="slack_http_installation_not_found",
                data={"slack_team_id": slack_team_id, "event_id": turn.event_id, "tenant_id": tenant_id},
            )
            return

        await _enqueue_slack_callback(
            HANDLER_SLACK_EVENT_CALLBACK,
            tenant_id=resolved_tenant_id,
            payload=payload,
        )

    async def dispatch_event_callback(self, payload: dict[str, Any], tenant_id: str | None = None) -> None:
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

        resolved_tenant_id = await self._resolve_tenant_id(slack_team_id, tenant_id=tenant_id)
        if resolved_tenant_id is None:
            logger.warning(
                "Ignoring Slack event callback for uninstalled workspace",
                event="slack_http_installation_not_found",
                data={"slack_team_id": slack_team_id, "event_id": turn.event_id, "tenant_id": tenant_id},
            )
            return

        await self._process_turn(tenant_id=resolved_tenant_id, turn=turn, payload=payload)

    async def enqueue_interactivity(self, payload: dict[str, Any], tenant_id: str | None = None) -> None:
        slack_team_id = interactivity_team_id(payload)
        if slack_team_id is None:
            logger.warning(
                "Ignoring Slack interactivity payload without team.id",
                event="slack_http_action_missing_team",
            )
            return

        action = normalize_regenerate_action(payload)
        if action is None:
            return
        if action.target.team_id != slack_team_id:
            logger.warning(
                "Ignoring Slack interactivity payload with mismatched team identity",
                event="slack_http_action_team_mismatch",
                data={"payload_team_id": slack_team_id, "target_team_id": action.target.team_id},
            )
            return

        resolved_tenant_id = await self._resolve_tenant_id(slack_team_id, tenant_id=tenant_id)
        if resolved_tenant_id is None:
            logger.warning(
                "Ignoring Slack interactivity payload for uninstalled workspace",
                event="slack_http_action_installation_not_found",
                data={"slack_team_id": slack_team_id, "tenant_id": tenant_id},
            )
            return

        await _enqueue_slack_callback(
            HANDLER_SLACK_INTERACTIVITY,
            tenant_id=resolved_tenant_id,
            payload=payload,
        )

    async def dispatch_interactivity(self, payload: dict[str, Any], tenant_id: str | None = None) -> None:
        slack_team_id = interactivity_team_id(payload)
        if slack_team_id is None:
            logger.warning(
                "Ignoring Slack interactivity payload without team.id",
                event="slack_http_action_missing_team",
            )
            return

        action = normalize_regenerate_action(payload)
        if action is None:
            return
        if action.target.team_id != slack_team_id:
            logger.warning(
                "Ignoring Slack interactivity payload with mismatched team identity",
                event="slack_http_action_team_mismatch",
                data={"payload_team_id": slack_team_id, "target_team_id": action.target.team_id},
            )
            return

        resolved_tenant_id = await self._resolve_tenant_id(slack_team_id, tenant_id=tenant_id)
        if resolved_tenant_id is None:
            logger.warning(
                "Ignoring Slack interactivity payload for uninstalled workspace",
                event="slack_http_action_installation_not_found",
                data={"slack_team_id": slack_team_id, "tenant_id": tenant_id},
            )
            return

        handler = _build_turn_handler(resolved_tenant_id)
        await handler.handle_regenerate(action)

    async def _process_turn(self, *, tenant_id: str, turn: SlackTurn, payload: dict[str, Any]) -> None:
        _, should_process = await self._integration_service.record_event_receipt(
            tenant_id=tenant_id,
            slack_team_id=turn.team_id,
            slack_event_id=turn.event_id or "",
            slack_event_type=event_callback_type(payload) or turn.route,
            payload=redact_value(payload),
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
            handler = _build_turn_handler(tenant_id)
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

    async def _resolve_tenant_id(self, slack_team_id: str, *, tenant_id: str | None = None) -> str | None:
        if tenant_id is not None:
            installation = await self._integration_service.get_installation(
                tenant_id=tenant_id,
                slack_team_id=slack_team_id,
            )
            if installation is not None:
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
            if installation is not None:
                return cached_tenant_id
            self._team_tenant_cache.pop(slack_team_id, None)
        for tenant_id in configured_slack_event_tenants():
            installation = await self._integration_service.get_installation(
                tenant_id=tenant_id,
                slack_team_id=slack_team_id,
            )
            if installation is not None:
                self._team_tenant_cache[slack_team_id] = tenant_id
                return tenant_id
        return None


def configured_slack_event_tenants() -> list[str]:
    """Return the tenant DBs this process is allowed to scan for Slack installs."""
    raw_sources = [
        settings.SLACK_EVENT_TENANTS,
        os.getenv("TENANT_NAMES"),
        os.getenv("PREWARM_TENANTS"),
        os.getenv("TENANT"),
        _database_url_tenant(),
    ]
    names: list[str] = []
    seen: set[str] = set()
    for raw in raw_sources:
        if not raw:
            continue
        for part in re.split(r"[\s,]+", raw):
            if not part:
                continue
            tenant_name = validate_tenant_name(part)
            if tenant_name in seen:
                continue
            names.append(tenant_name)
            seen.add(tenant_name)
    for tenant_name in get_initialized_tenants():
        tenant_name = validate_tenant_name(tenant_name)
        if tenant_name not in seen:
            names.append(tenant_name)
            seen.add(tenant_name)
    return names


def _database_url_tenant() -> str | None:
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        return None
    return (urlparse(database_url).path or "").lstrip("/") or None


def _slack_client_factory(bot_token: str):
    from slack_sdk.web.async_client import AsyncWebClient

    return AsyncWebClient(token=bot_token)


def _build_turn_handler(tenant_id: str):
    if _turn_handler_factory is None:
        raise RuntimeError("Slack turn handler factory is not registered.")
    return _turn_handler_factory(
        tenant_id=tenant_id,
        slack_client_factory=_slack_client_factory,
    )


async def _enqueue_slack_callback(handler_name: str, *, tenant_id: str, payload: dict[str, Any]) -> None:
    async with tenant_context(tenant_id):
        await enqueue_outbox(
            handler_name,
            {
                "tenant_id": tenant_id,
                "payload": payload,
            },
        )


def _outbox_payload(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("Slack outbox payload must be an object.")
    return value


def _outbox_tenant_id(value: Any) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("Slack outbox tenant_id must be a non-empty string.")
    return validate_tenant_name(value)


async def _handle_slack_event_callback_outbox(payload: dict[str, Any]) -> None:
    tenant_id = _outbox_tenant_id(payload.get("tenant_id"))
    event_payload = _outbox_payload(payload.get("payload"))
    async with tenant_context(tenant_id):
        await SlackHttpDispatcher().dispatch_event_callback(event_payload, tenant_id=tenant_id)


async def _handle_slack_interactivity_outbox(payload: dict[str, Any]) -> None:
    tenant_id = _outbox_tenant_id(payload.get("tenant_id"))
    interactivity_payload = _outbox_payload(payload.get("payload"))
    async with tenant_context(tenant_id):
        await SlackHttpDispatcher().dispatch_interactivity(interactivity_payload, tenant_id=tenant_id)


register_outbox_handler(HANDLER_SLACK_EVENT_CALLBACK, _handle_slack_event_callback_outbox)
register_outbox_handler(HANDLER_SLACK_INTERACTIVITY, _handle_slack_interactivity_outbox)


@cache
def get_slack_http_dispatcher() -> SlackHttpDispatcher:
    return SlackHttpDispatcher()
