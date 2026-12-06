"""Bounded refresh orchestration for per-user MCP tool projections."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from contextlib import suppress

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from framework.agents.shared_registry import get_agent_registry
from framework.database.connection import get_database
from framework.integrations.directory import directory_entry_id_for_server
from framework.integrations.failure_ledger import record_integration_success
from framework.logging.enhanced_logger import get_logger
from framework.mcp.client import McpClientError, McpDiscoveryResult
from framework.mcp.credentials import McpCredentialRecord, headers_for_credential
from framework.mcp.models import McpServerRecord
from framework.mcp.oauth_flow import OAUTH_STATE_TTL_SECONDS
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
        not server.available
        or server.auth_type != "oauth"
        or credential.status not in ("active", "pending_projection")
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
    if oauth_token_needs_refresh(current):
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
        allow_pending_projection=current.status == "pending_projection",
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
            expected_server=server,
        )
        await McpService.replace_user_tool_access(
            server_id=server.id,
            user_id=current.user_id,
            credential_grant_id=current.oauth_grant_id,
            discovery=discovery,
            session=db_session,
            expected_credential_updated_at=current.updated_at,
        )
        await db_session.commit()

    provisioned = await _provision_new_neutral_definitions(server=server, actor_user_id=current.user_id)
    if current.status == "pending_projection":
        if not provisioned:
            raise McpServiceError("MCP tool definitions are not yet ready for the new grant")
        async with (await get_database()).async_session_factory() as session, session.begin():
            await activate_projected_oauth_grant(session, server=server, credential=current)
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
    actor_user_id: str,
) -> bool:
    """Import newly observed definitions without broadening any user's access."""
    try:
        provisioned = await McpService.import_catalog_tools(
            server=server,
            created_by_user_id=actor_user_id,
        )
        if not provisioned:
            return True
        tool_registry.invalidate_tenant_state()
        with suppress(RuntimeError):
            await get_agent_registry().invalidate_cache()
        return True
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - projection remains valid if neutral import fails
        logger.warning(
            "MCP projection refreshed but neutral tool provisioning failed",
            event="mcp.projection.provision_failed",
            data={"server_id": server.id, "error": redact_text(str(exc))},
        )

        return False


async def activate_projected_oauth_grant(
    session: AsyncSession, *, server: McpServerRecord, credential: McpCredentialRecord
) -> McpCredentialRecord:
    """Publish a fully provisioned grant and its bound card completion in the same transaction."""
    from framework.integrations.action_completion import (  # noqa: PLC0415  # LAYER-1: cycle via framework.integrations.action_completion
        complete_bound_oauth_action_in_session,
    )

    if credential.oauth_grant_id is None or credential.user_id is None:
        raise McpServiceError("Projected OAuth credential has no user grant identity")
    activated = await McpService.activate_oauth_grant(
        server_id=server.id, credential_id=credential.id, oauth_grant_id=credential.oauth_grant_id, session=session
    )
    states = await session.execute(
        sa.text(
            "WITH completed AS (UPDATE mcp_oauth_states SET flow_status = 'completed', failure_reason = NULL, "
            "expires_at=timezone('utc',clock_timestamp())+make_interval(secs=>:result_ttl) "
            "WHERE server_id = CAST(:server_id AS uuid) AND user_id = :user_id "
            "AND credential_grant_id = CAST(:grant_id AS uuid) AND consumed_at IS NOT NULL "
            "AND flow_status = 'pending' RETURNING state) SELECT state FROM completed "
            "UNION SELECT action_flow_id AS state FROM integration_action_requests "
            "WHERE user_id=:user_id AND credential_grant_id=CAST(:grant_id AS uuid) "
            "AND resolved_at IS NULL AND dismissed_at IS NULL AND action_flow_id IS NOT NULL "
            "AND action_entry_id IS NOT NULL"
        ),
        {
            "server_id": server.id,
            "user_id": credential.user_id,
            "grant_id": credential.oauth_grant_id,
            "result_ttl": OAUTH_STATE_TTL_SECONDS,
        },
    )
    payload = credential.plaintext_payload()
    if not isinstance(payload, dict) or not isinstance(payload.get("tokens"), dict):
        raise McpServiceError("Projected OAuth credential has no token payload")
    scopes = payload["tokens"].get("scope")
    if scopes is not None and not isinstance(scopes, str):
        raise McpServiceError("Projected OAuth grant scopes must be a string")
    await record_integration_success(
        session,
        user_id=credential.user_id,
        entry_id=directory_entry_id_for_server(server),
        auth_succeeded=True,
        granted_capabilities=scopes.split(" ") if scopes is not None else (),
    )
    for row in states:
        await complete_bound_oauth_action_in_session(
            session, flow_id=row.state, user_id=credential.user_id, credential_grant_id=credential.oauth_grant_id
        )
    return activated


__all__ = ["refresh_projection_candidates", "refresh_user_projection"]
