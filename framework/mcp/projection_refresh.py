"""Bounded refresh orchestration for per-user MCP tool projections."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from contextlib import suppress

from config.settings import MAIN_AGENT_NAME
from framework.agents.shared_registry import get_agent_registry
from framework.database.connection import get_database
from framework.logging.enhanced_logger import get_logger
from framework.mcp.client import McpClientError, McpDiscoveryResult
from framework.mcp.credentials import McpCredentialRecord, headers_for_credential
from framework.mcp.models import McpServerRecord
from framework.mcp.service import McpService, McpServiceError
from framework.mcp.token_refresh import oauth_token_needs_refresh, refresh_oauth_credential
from framework.registry import tool_registry
from framework.security.redaction import redact_text

logger = get_logger()


async def refresh_user_projection(
    *,
    server: McpServerRecord,
    credential: McpCredentialRecord,
    tenant_id: str,
    reason: str,
) -> McpDiscoveryResult:
    """Refresh one exact OAuth grant, merging observations without global removal."""
    if (
        server.status != "active"
        or server.auth_type != "oauth"
        or credential.status != "active"
        or credential.auth_type != "oauth"
        or credential.credential_scope != "user"
        or credential.user_id is None
        or credential.oauth_grant_id is None
        or credential.server_id != server.id
    ):
        raise McpServiceError("MCP user projection refresh requires one active OAuth user grant")
    assert credential.user_id is not None
    assert credential.oauth_grant_id is not None

    current = credential
    if current.refreshable and oauth_token_needs_refresh(current):
        current = await refresh_oauth_credential(
            server=server,
            credential=current,
            reason=f"projection_{reason}",
        )
    if current.oauth_grant_id != credential.oauth_grant_id:
        raise McpServiceError("OAuth credential changed before its user projection refresh began")
    if current.user_id is None or current.oauth_grant_id is None:
        raise McpServiceError("Refreshed OAuth credential lost its user grant identity")

    headers = headers_for_credential(
        current,
        credential_scope="user",
        supports_async=False,
        tenant_id=tenant_id,
        tenant_context_header=server.tenant_context_header,
    )
    try:
        discovery = await McpService.discover_url(server.endpoint_url, headers=headers)
    except McpClientError as exc:
        if exc.status_code == 401:
            await McpService.set_oauth_grant_needs_reauth(
                server_id=server.id,
                credential_id=current.id,
                oauth_grant_id=current.oauth_grant_id,
            )
        raise

    async with (await get_database()).async_session_factory() as db_session:
        await McpService.merge_user_discovery_into_catalog(
            server.id,
            discovery=discovery,
            session=db_session,
        )
        await McpService.replace_user_tool_access(
            server_id=server.id,
            user_id=current.user_id,
            credential_grant_id=current.oauth_grant_id,
            discovery=discovery,
            session=db_session,
        )
        await db_session.commit()

    await _provision_new_neutral_definitions(
        server=server,
        discovery=discovery,
        actor_user_id=current.user_id,
    )
    return discovery


async def refresh_projection_candidates(
    *,
    credentials: Iterable[McpCredentialRecord],
    tenant_id: str,
    concurrency: int,
    reason: str,
) -> int:
    """Refresh a pre-bounded candidate set with bounded remote concurrency."""
    candidates = list(credentials)
    if not candidates:
        return 0
    if concurrency < 1:
        raise ValueError("concurrency must be positive")
    servers = await McpService.list_servers_by_ids(candidate.server_id for candidate in candidates)
    servers_by_id = {server.id: server for server in servers}
    semaphore = asyncio.Semaphore(concurrency)

    async def refresh_one(candidate: McpCredentialRecord) -> bool:
        server = servers_by_id.get(candidate.server_id)
        if server is None:
            return False
        async with semaphore:
            try:
                await refresh_user_projection(
                    server=server,
                    credential=candidate,
                    tenant_id=tenant_id,
                    reason=reason,
                )
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - isolate one grant from the bounded batch
                logger.warning(
                    "MCP user tool projection refresh failed",
                    event="mcp.projection.refresh_failed",
                    data={
                        "server_id": candidate.server_id,
                        "credential_id": candidate.id,
                        "reason": reason,
                        "error": redact_text(str(exc)),
                    },
                )
                return False

    results = await asyncio.gather(*(refresh_one(candidate) for candidate in candidates))
    return sum(results)


async def _provision_new_neutral_definitions(
    *,
    server: McpServerRecord,
    discovery: McpDiscoveryResult,
    actor_user_id: str,
) -> None:
    """Import newly observed definitions without broadening any user's access."""
    try:
        provisioned = await McpService.provision_catalog_tools_to_agent(
            server=server,
            discovery=discovery,
            created_by_user_id=actor_user_id,
            credential_scope_policy="user_required",
            agent_name=MAIN_AGENT_NAME,
        )
        if not provisioned:
            return
        tool_registry.invalidate_tenant_state()
        with suppress(RuntimeError):
            await get_agent_registry().invalidate_cache()
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - projection remains valid if neutral import fails
        logger.warning(
            "MCP projection refreshed but neutral tool provisioning failed",
            event="mcp.projection.provision_failed",
            data={"server_id": server.id, "error": redact_text(str(exc))},
        )


__all__ = ["refresh_projection_candidates", "refresh_user_projection"]
