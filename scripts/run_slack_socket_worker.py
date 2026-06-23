"""Run the standalone Slack Socket Mode worker for one tenant.

This process is intentionally separate from web replicas. Set `TENANT` or
`SLACK_TENANT_ID` to the tenant database that owns the Slack installation.
"""

from __future__ import annotations

import asyncio
import os
import sys

from app.slack_turn_handler import SlackAgentTurnHandler
from config.settings import settings
from framework.database.connection import tenant_context
from framework.logging.enhanced_logger import get_logger
from framework.services.slack_integration_service import get_slack_integration_service
from framework.slack.events import SlackTurn
from framework.slack.interactive import SlackRegenerateAction
from framework.slack.socket_worker import run_bolt_socket_mode_worker

logger = get_logger()


def _tenant_id() -> str:
    tenant = os.getenv("SLACK_TENANT_ID") or os.getenv("TENANT")
    if not tenant:
        raise RuntimeError("Set SLACK_TENANT_ID or TENANT before starting the Slack Socket Mode worker.")
    return tenant


def _slack_client_factory(bot_token: str):
    from slack_sdk.web.async_client import AsyncWebClient

    return AsyncWebClient(token=bot_token)


def _resolve_app_token(*, tenant_id: str, tenant_app_token: str | None) -> str:
    if tenant_app_token:
        return tenant_app_token
    legacy_app_token = settings.SLACK_APP_TOKEN.strip() if settings.SLACK_APP_TOKEN else None
    if legacy_app_token:
        logger.warning(
            "Using deprecated SLACK_APP_TOKEN fallback for Slack Socket Mode worker",
            event="slack_socket_worker_legacy_app_token",
            data={"tenant_id": tenant_id},
        )
        return legacy_app_token
    raise RuntimeError("Slack app token is not configured for this tenant.")


async def _main() -> int:
    tenant_id = _tenant_id()
    integration_service = get_slack_integration_service()
    async with tenant_context(tenant_id):
        app_credentials = await integration_service.get_app_credentials(tenant_id=tenant_id)
    app_token = _resolve_app_token(tenant_id=tenant_id, tenant_app_token=app_credentials.app_token)

    handler = SlackAgentTurnHandler(
        tenant_id=tenant_id,
        slack_client=None,
        integration_service=integration_service,
        slack_client_factory=_slack_client_factory,
    )

    async def dedupe(turn: SlackTurn) -> bool:
        event_id = turn.event_id or turn.message_id
        async with tenant_context(tenant_id):
            receipt, created = await integration_service.record_event_receipt(
                tenant_id=tenant_id,
                slack_team_id=turn.team_id,
                slack_event_id=event_id,
                slack_event_type=turn.route,
                payload=dict(turn.origin_metadata),
            )
            if created or receipt.processing_status == "failed":
                await integration_service.mark_event_receipt(
                    tenant_id=tenant_id,
                    slack_team_id=turn.team_id,
                    slack_event_id=event_id,
                    processing_status="processing",
                    error_info=None,
                )
                return True
        return False

    async def handle_turn(turn: SlackTurn) -> None:
        event_id = turn.event_id or turn.message_id
        try:
            await handler.handle_turn(turn)
        except Exception as exc:
            async with tenant_context(tenant_id):
                await integration_service.mark_event_receipt(
                    tenant_id=tenant_id,
                    slack_team_id=turn.team_id,
                    slack_event_id=event_id,
                    processing_status="failed",
                    error_info={"error": str(exc)},
                )
            raise
        async with tenant_context(tenant_id):
            await integration_service.mark_event_receipt(
                tenant_id=tenant_id,
                slack_team_id=turn.team_id,
                slack_event_id=event_id,
                processing_status="processed",
                error_info=None,
            )

    async def handle_regenerate(action: SlackRegenerateAction) -> None:
        async with tenant_context(tenant_id):
            await handler.handle_regenerate(action)

    async with tenant_context(tenant_id):
        await run_bolt_socket_mode_worker(
            app_token=app_token,
            turn_handler=handle_turn,
            deduper=dedupe,
            max_concurrency=settings.SLACK_SOCKET_MODE_CONCURRENCY,
            regenerate_handler=handle_regenerate,
        )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(_main()))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except Exception as exc:  # noqa: BLE001
        print(f"Slack Socket Mode worker failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
