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

from app.slack_http_dispatcher import register_app_slack_turn_handler_factory
from config.settings import settings
from framework.database.connection import tenant_context
from framework.logging.enhanced_logger import get_logger
from framework.services.slack_integration_service import (
    SlackAppNotConfiguredError,
    SlackIntegrationError,
    SlackIntegrationService,
    get_slack_integration_service,
)
from framework.slack.events import SlackTurn
from framework.slack.http_dispatcher import SlackHttpDispatcher
from framework.slack.interactive import SlackRegenerateAction
from framework.slack.socket_worker import run_bolt_socket_mode_worker
from framework.tenant_discovery import resolve_business_tenants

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
        await dispatcher.dispatch_turn(
            tenant_id=tenant_id,
            turn=turn,
            slack_event_type=turn.route,
            receipt_payload=_receipt_payload(turn),
        )

    async def handle_regenerate(action: SlackRegenerateAction) -> None:
        await dispatcher.dispatch_regenerate_action(tenant_id=tenant_id, action=action)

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
            await run_bolt_socket_mode_worker(
                app_token=tokens.app_token,
                bot_token=tokens.bot_token,
                turn_handler=handle_turn,
                max_concurrency=settings.SLACK_SOCKET_MODE_CONCURRENCY,
                regenerate_handler=handle_regenerate,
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


async def _supervise_socket_workers(
    *,
    integration_service: SlackIntegrationService,
    dispatcher: SlackHttpDispatcher,
) -> None:
    discovery_interval = max(1, settings.SLACK_SOCKET_MODE_TENANT_DISCOVERY_INTERVAL_SECONDS)
    consecutive_discovery_failures = 0
    tasks: dict[str, asyncio.Task[None]] = {}
    try:
        while True:
            try:
                tenant_ids = await asyncio.to_thread(_discover_socket_mode_tenants)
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
                tenant_ids = []
            else:
                consecutive_discovery_failures = 0

            desired = set(tenant_ids)
            for tenant_id in sorted(desired - set(tasks)):
                logger.info(
                    "Discovered Slack Socket Mode tenant",
                    event="slack_socket_worker_tenant_discovered",
                    data={"tenant_id": tenant_id},
                )
                tasks[tenant_id] = asyncio.create_task(
                    _run_tenant_socket_worker(
                        tenant_id=tenant_id,
                        integration_service=integration_service,
                        dispatcher=dispatcher,
                    ),
                    name=f"slack-socket-{tenant_id}",
                )

            removed = set(tasks) - desired
            for tenant_id in sorted(removed):
                task = tasks.pop(tenant_id)
                logger.info(
                    "Stopping Slack Socket Mode tenant worker after tenant discovery changed",
                    event="slack_socket_worker_tenant_removed",
                    data={"tenant_id": tenant_id},
                )
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

            await asyncio.sleep(discovery_interval)
    finally:
        for task in tasks.values():
            task.cancel()
        await asyncio.gather(*tasks.values(), return_exceptions=True)


def _receipt_payload(turn: SlackTurn) -> dict[str, Any]:
    if isinstance(turn.raw_payload, dict):
        return dict(turn.raw_payload)
    return dict(turn.origin_metadata)


async def _initialize_agentflow_runtime() -> None:
    """Initialize shared runtime state required by in-process Slack chat turns."""
    from app.endpoints.shared import set_agent_registry
    from framework.bootstrap.startup import get_application
    from framework.tools.tool_pool import init_tool_pools

    init_tool_pools()
    application = await get_application()
    if application.registry is None:
        raise RuntimeError("AgentFlow application startup did not initialize the agent registry.")
    set_agent_registry(application.registry)
    logger.info(
        "AgentFlow runtime initialized for Slack Socket Mode worker",
        event="slack_socket_worker_runtime_initialized",
    )


async def _main() -> int:
    register_app_slack_turn_handler_factory()
    await _initialize_agentflow_runtime()
    integration_service = get_slack_integration_service()
    dispatcher = SlackHttpDispatcher(integration_service=integration_service)
    await _supervise_socket_workers(
        integration_service=integration_service,
        dispatcher=dispatcher,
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
