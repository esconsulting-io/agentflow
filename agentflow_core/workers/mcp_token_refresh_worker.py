"""Background worker that proactively refreshes expiring MCP OAuth credentials.

``app.lifespan._run_mcp_token_refresh_worker`` calls ``poll_tenant`` once per initialised tenant per interval.

Each scan selects active, refreshable oauth credentials whose access token
expires within the configured lead window and refreshes each through
``refresh_oauth_credential`` (the single-flight lock makes this safe alongside
request-path refreshes). Per-credential failures are logged and skipped;
``McpReauthRequiredError`` is expected (the status is already flipped) and logged
at info, not error. No tokens or secrets are ever logged.
"""

from __future__ import annotations

from agentflow_core.config.settings import MCP_TOKEN_REFRESH_LEAD_SECONDS
from agentflow_core.database.connection import tenant_context
from agentflow_core.mcp.errors import McpReauthRequiredError, McpTokenRefreshError
from agentflow_core.mcp.service import McpService
from agentflow_core.mcp.token_refresh import refresh_oauth_credential
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.security.redaction import redact_text

logger = get_logger()


async def poll_tenant(tenant: str, *, lead_seconds: int = MCP_TOKEN_REFRESH_LEAD_SECONDS) -> int:
    """Refresh expiring oauth credentials for a single tenant.

    Returns the number of credentials successfully refreshed. The tenant context selects both the tenant
    database and the refresh lock key.
    """
    refreshed = 0
    async with tenant_context(tenant):
        due = await McpService.list_oauth_credentials_due_for_refresh(within_seconds=lead_seconds)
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
            except Exception:  # noqa: BLE001 - one credential must not stop the tenant scan.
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


__all__ = ["poll_tenant"]
