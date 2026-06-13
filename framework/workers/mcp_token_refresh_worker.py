"""Background worker that proactively refreshes expiring MCP OAuth credentials.

Started from ``app.lifespan._run_mcp_token_refresh_worker``; shape mirrors
``framework.workers.outbox_worker`` — a thin ``poll_tenant`` the lifespan loop
calls once per initialised tenant per interval, with explicit tenant-context
set/reset so the per-tenant DB engine resolves correctly.

Each scan selects active, refreshable oauth credentials whose access token
expires within the configured lead window and refreshes each through
``refresh_oauth_credential`` (the single-flight lock makes this safe alongside
request-path refreshes). Per-credential failures are logged and skipped;
``McpReauthRequiredError`` is expected (the status is already flipped) and logged
at info, not error. No tokens or secrets are ever logged.
"""

from __future__ import annotations

from config.settings import MCP_TOKEN_REFRESH_LEAD_SECONDS
from framework.database.connection import set_current_tenant
from framework.logging.enhanced_logger import get_logger
from framework.mcp.service import McpService
from framework.mcp.token_refresh import (
    McpReauthRequiredError,
    McpTokenRefreshError,
    refresh_oauth_credential,
)
from framework.security.redaction import redact_text

logger = get_logger()


async def poll_tenant(tenant: str, *, lead_seconds: int = MCP_TOKEN_REFRESH_LEAD_SECONDS) -> int:
    """Refresh expiring oauth credentials for a single tenant.

    Returns the number of credentials successfully refreshed. Wraps the work in
    explicit tenant-context set/reset so DB engine resolution and the refresh
    lock key both pick the right tenant.
    """
    set_current_tenant(tenant)
    refreshed = 0
    try:
        due = await McpService.list_oauth_credentials_due_for_refresh(within_seconds=lead_seconds)
        if not due:
            return 0
        for credential in due:
            server = await McpService.get_server(credential.server_id)
            if server is None:
                continue
            try:
                await refresh_oauth_credential(
                    server=server,
                    credential=credential,
                    reason="background_worker",
                )
                refreshed += 1
            except McpReauthRequiredError as exc:
                # Expected terminal state: the status was already flipped to
                # needs_reauth. Info, not error — a human must re-authorize.
                logger.info(
                    "MCP OAuth credential needs re-authorization",
                    event="mcp.oauth.worker.needs_reauth",
                    data={
                        "tenant": tenant,
                        "server_id": server.id,
                        "credential_scope": exc.credential_scope,
                    },
                )
            except McpTokenRefreshError as exc:
                # Transient: status unchanged, the next scan retries.
                logger.warning(
                    "MCP OAuth credential refresh failed transiently",
                    event="mcp.oauth.worker.refresh_failed",
                    data={
                        "tenant": tenant,
                        "server_id": server.id,
                        "credential_scope": credential.credential_scope,
                        "reason": redact_text(str(exc)),
                    },
                )
            except Exception:
                logger.error(
                    "MCP OAuth credential refresh raised unexpectedly",
                    event="mcp.oauth.worker.refresh_error",
                    data={
                        "tenant": tenant,
                        "server_id": server.id,
                        "credential_scope": credential.credential_scope,
                    },
                    exc_info=True,
                )
        if refreshed:
            logger.info(
                "MCP OAuth token refresh worker refreshed credentials",
                event="mcp.oauth.worker.refreshed",
                data={"tenant": tenant, "refreshed": refreshed},
            )
        return refreshed
    finally:
        set_current_tenant(None)


__all__ = ["poll_tenant"]
