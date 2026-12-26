"""Run the tenant-scoped Slack Socket Mode supervisor.

This process is intentionally separate from web replicas. It discovers tenant
databases using the same precedence as tenant migrations: ``TENANT``,
``TENANT_NAMES``/``TENANT_DATABASES``, then PostgreSQL discovery. Each tenant
must save its own Slack app-level token in the tenant Slack settings before its
Socket Mode connection can start.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import sys
from typing import Any
from urllib.parse import urlencode
import uuid

from agentflow_core.config.settings import settings
from agentflow_core.database.connection import tenant_context
from agentflow_core.extensions.loader import load_configured_extensions
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.slack.commands import parse_slack_command
from agentflow_core.slack.events import SlackTurn
from agentflow_core.slack.http_dispatcher import SlackHttpDispatcher, get_slack_http_dispatcher
from agentflow_core.slack.slack_integration_service import (
    SlackAppNotConfiguredError,
    SlackIntegrationError,
    SlackIntegrationService,
    get_slack_integration_service,
)
from agentflow_core.slack.socket_worker import run_bolt_socket_mode_worker
from agentflow_core.slack.turn_job import SlackTurnJob, queue_slack_turn
from agentflow_core.tenant_discovery import resolve_business_tenants

logger = get_logger()


class SlackSocketTenantConfigError(RuntimeError):
    """Raised when configured Slack Socket Mode state is invalid."""


class SlackSocketTenantDormantError(RuntimeError):
    """Raised when a tenant has not enabled the optional Slack Socket Mode integration."""


@dataclass(frozen=True)
class SlackSocketTenantTokens:
    """Tenant-owned Slack tokens required to open one Socket Mode connection."""

    app_token: str
    bot_token: str
    slack_team_id: str


def _discover_socket_mode_tenants() -> list[str]:
    return resolve_business_tenants()


def _resolve_app_token(*, tenant_id: str, tenant_app_token: str | None) -> str:
    app_token = tenant_app_token.strip() if isinstance(tenant_app_token, str) else ""
    if app_token:
        return app_token
    raise SlackSocketTenantDormantError(f"Slack Socket Mode app token is not configured for tenant {tenant_id!r}.")


def _resolve_bot_token(*, tenant_id: str, slack_team_id: str, bot_token: str | None) -> str:
    token = bot_token.strip() if isinstance(bot_token, str) else ""
    if token:
        return token
    raise SlackSocketTenantConfigError(
        f"Slack bot token is not configured for tenant {tenant_id!r} workspace {slack_team_id!r}."
    )


async def _load_tenant_socket_tokens(
    *,
    tenant_id: str,
    integration_service: SlackIntegrationService,
) -> SlackSocketTenantTokens:
    try:
        async with tenant_context(tenant_id):
            app_credentials = await integration_service.get_app_credentials(tenant_id=tenant_id)
            installations = await integration_service.list_installations(tenant_id=tenant_id, include_disabled=False)
            if not installations:
                raise SlackSocketTenantDormantError(f"Slack app is not installed for tenant {tenant_id!r}.")
            installation = installations[0]
            slack_team_id = str(installation.slack_team_id)
            installation_tokens = await integration_service.get_installation_tokens(
                tenant_id=tenant_id,
                slack_team_id=slack_team_id,
            )
    except (SlackSocketTenantConfigError, SlackSocketTenantDormantError):
        raise
    except SlackAppNotConfiguredError as exc:
        raise SlackSocketTenantDormantError(str(exc)) from exc
    except (SlackIntegrationError, RuntimeError, ValueError) as exc:
        raise SlackSocketTenantConfigError(str(exc)) from exc
    return SlackSocketTenantTokens(
        app_token=_resolve_app_token(tenant_id=tenant_id, tenant_app_token=app_credentials.app_token),
        bot_token=_resolve_bot_token(
            tenant_id=tenant_id,
            slack_team_id=slack_team_id,
            bot_token=installation_tokens.bot_token,
        ),
        slack_team_id=slack_team_id,
    )


async def _run_tenant_socket_worker(
    *,
    tenant_id: str,
    integration_service: SlackIntegrationService,
    dispatcher: SlackHttpDispatcher,
) -> None:
    retry_delay = max(1, settings.SLACK_SOCKET_MODE_RECONNECT_DELAY_SECONDS)
    dormant_retry_delay = max(1, settings.SLACK_SOCKET_MODE_TENANT_DISCOVERY_INTERVAL_SECONDS)
    last_dormant_reason: str | None = None

    async def handle_turn(turn: SlackTurn) -> None:
        await queue_slack_turn(
            tenant_id=tenant_id,
            request=SlackTurnJob(bot_id=integration_service.bot_id, kind="event", payload=dict(turn.raw_payload)),
            delivery_id=turn.event_id,
        )

    async def handle_regenerate(payload: dict[str, Any]) -> None:
        await dispatcher.enqueue_interactivity(payload, tenant_id)

    async def handle_inline(payload: dict[str, Any]) -> dict[str, Any] | None:
        return await dispatcher.respond_interactivity(payload, tenant_id)

    async def handle_command(payload: dict[str, Any]) -> None:
        command = parse_slack_command(urlencode(payload).encode())
        bot = await integration_service.require_bot(tenant_id=tenant_id)
        if command.command not in bot.commands:
            raise ValueError("Slack command is not configured for this bot.")
        installation = await integration_service.require_enabled_installation(
            tenant_id=tenant_id,
            slack_team_id=command.team_id,
        )
        if installation.app_id != command.api_app_id:
            raise ValueError("Slack command app identity does not match this bot.")
        await queue_slack_turn(
            tenant_id=tenant_id,
            request=SlackTurnJob(
                bot_id=integration_service.bot_id, kind="command", payload=command.model_dump(mode="json")
            ),
            delivery_id=str(command.invocation_id),
        )

    while True:
        try:
            tokens = await _load_tenant_socket_tokens(
                tenant_id=tenant_id,
                integration_service=integration_service,
            )
            last_dormant_reason = None
            logger.info(
                "Starting tenant Slack Socket Mode connection",
                event="slack_socket_worker_tenant_start",
                data={"tenant_id": tenant_id, "slack_team_id": tokens.slack_team_id},
            )
            bot = await integration_service.require_bot(tenant_id=tenant_id)
            await run_bolt_socket_mode_worker(
                app_token=tokens.app_token,
                bot_token=tokens.bot_token,
                turn_handler=handle_turn,
                max_concurrency=settings.SLACK_SOCKET_MODE_CONCURRENCY,
                regenerate_handler=handle_regenerate,
                commands=bot.commands,
                command_handler=handle_command,
                inline_handler=handle_inline,
            )
        except asyncio.CancelledError:
            raise
        except SlackSocketTenantDormantError as exc:
            reason = str(exc)
            if reason != last_dormant_reason:
                logger.info(
                    "Slack Socket Mode is dormant for tenant",
                    event="slack_socket_worker_tenant_dormant",
                    data={"tenant_id": tenant_id, "reason": reason},
                )
                last_dormant_reason = reason
            await asyncio.sleep(dormant_retry_delay)
            continue
        except SlackSocketTenantConfigError as exc:
            last_dormant_reason = None
            logger.warning(
                "Slack Socket Mode tenant configuration is incomplete; retrying",
                event="slack_socket_worker_tenant_config_missing",
                data={"tenant_id": tenant_id, "reason": str(exc), "retry_delay_seconds": retry_delay},
            )
        except Exception as exc:
            last_dormant_reason = None
            logger.exception(
                "Slack Socket Mode tenant worker failed; retrying",
                event="slack_socket_worker_tenant_failed",
                data={"tenant_id": tenant_id, "error": str(exc), "retry_delay_seconds": retry_delay},
            )
        await asyncio.sleep(retry_delay)


async def _discover_socket_mode_bots() -> set[tuple[str, uuid.UUID, str]]:
    """``(tenant, bot, revision)`` for every active Slack bot; a revision change restarts that bot's socket."""
    desired: set[tuple[str, uuid.UUID, str]] = set()
    for tenant_id in await asyncio.to_thread(_discover_socket_mode_tenants):
        async with tenant_context(tenant_id):
            bots = await get_slack_integration_service().list_bots(tenant_id=tenant_id)
        desired.update((tenant_id, bot.id, bot.updated_at.isoformat()) for bot in bots if bool(bot.is_active))
    return desired


async def _supervise_socket_workers() -> None:
    """One supervisor for every tenant's bots: per-bot socket tasks under the discovery-failure budget."""
    discovery_interval = max(1, settings.SLACK_SOCKET_MODE_TENANT_DISCOVERY_INTERVAL_SECONDS)
    consecutive_discovery_failures = 0
    tasks: dict[tuple[str, uuid.UUID, str], asyncio.Task[None]] = {}
    try:
        while True:
            try:
                desired = await _discover_socket_mode_bots()
            except Exception as exc:
                consecutive_discovery_failures += 1
                # ECS injects secrets at task startup. A process retry cannot
                # refresh stale credentials; let the service replace this task.
                if consecutive_discovery_failures >= 3:
                    raise RuntimeError(
                        "Slack Socket Mode tenant discovery failed repeatedly; "
                        "task replacement is required to reload credentials."
                    ) from None
                logger.exception(
                    "Slack Socket Mode tenant discovery failed; retrying",
                    event="slack_socket_worker_discovery_failed",
                    data={"error": str(exc), "retry_delay_seconds": discovery_interval},
                )
                desired = set()
            else:
                consecutive_discovery_failures = 0

            for key in sorted(tasks.keys() - desired):
                task = tasks.pop(key)
                logger.info(
                    "Stopping Slack Socket Mode bot worker after discovery changed",
                    event="slack_socket_worker_tenant_removed",
                    data={"tenant_id": key[0], "bot_id": str(key[1])},
                )
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            for key in sorted(desired - tasks.keys()):
                tenant_id, bot_id, _revision = key
                logger.info(
                    "Discovered Slack Socket Mode bot",
                    event="slack_socket_worker_tenant_discovered",
                    data={"tenant_id": tenant_id, "bot_id": str(bot_id)},
                )
                tasks[key] = asyncio.create_task(
                    _run_tenant_socket_worker(
                        tenant_id=tenant_id,
                        integration_service=get_slack_integration_service(bot_id),
                        dispatcher=get_slack_http_dispatcher(bot_id),
                    ),
                    name=f"slack-socket-{tenant_id}-{bot_id}",
                )
            # Surface an unexpected bot worker failure instead of silently retaining a dead task.
            for key, task in list(tasks.items()):
                if task.done():
                    del tasks[key]
                    await task
            await asyncio.sleep(discovery_interval)
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)


async def _main() -> int:
    load_configured_extensions()
    await _supervise_socket_workers()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(asyncio.run(_main()))
    except KeyboardInterrupt:
        raise SystemExit(130) from None
    except Exception as exc:  # noqa: BLE001
        print(f"Slack Socket Mode worker failed: {exc}", file=sys.stderr)
        raise SystemExit(1) from exc
