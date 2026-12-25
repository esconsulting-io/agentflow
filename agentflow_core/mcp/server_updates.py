"""SQL writes that apply an MCP server update: the server row and the credentials it no longer fits."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import sqlalchemy as sa
from sqlalchemy.ext.asyncio import AsyncSession

from agentflow_core.oauth.flow_states import fail_pending_server_flows
from agentflow_core.utils.datetime_utils import utc_now_aware

if TYPE_CHECKING:
    # Type-only: importing framework.mcp at runtime would run the package __init__ and join its import cycle.
    from agentflow_core.mcp_contract import McpServerRecord


async def write_server_update(
    session: AsyncSession,
    server_id: str,
    next_server: McpServerRecord,
    *,
    rewrite_secret: bool,
    secret_ciphertext: Any,
    endpoint_changed: bool,
) -> None:
    """Write ``next_server`` to its row; a changed endpoint also clears the cached discovery catalog."""
    await session.execute(
        sa.text("""
                    UPDATE mcp_servers
                    SET display_name = :display_name,
                        description = :description,
                        icon = :icon,
                        endpoint_url = :endpoint_url,
                        available = :available,
                        auth_type = :auth_type,
                        trust_read_only_hints = :trust_read_only_hints,
                        tenant_context_header = :tenant_context_header,
                        oauth_issuer = :oauth_issuer,
                        oauth_client_id = :oauth_client_id,
                        oauth_scopes = :oauth_scopes,
                        oauth_resource = :oauth_resource,
                        oauth_client_secret_encrypted = CASE
                            WHEN :rewrite_secret THEN :oauth_client_secret_encrypted
                            ELSE oauth_client_secret_encrypted
                        END,
                        last_catalog = CASE WHEN :endpoint_changed THEN NULL ELSE last_catalog END,
                        catalog_digest = CASE WHEN :endpoint_changed THEN NULL ELSE catalog_digest END,
                        last_discovered_at = CASE WHEN :endpoint_changed THEN NULL ELSE last_discovered_at END,
                        updated_at = :updated_at
                    WHERE id = :server_id
                """),
        {
            "server_id": server_id,
            "display_name": next_server.display_name,
            "description": next_server.description,
            "icon": next_server.icon,
            "endpoint_url": next_server.endpoint_url,
            "available": next_server.available,
            "auth_type": next_server.auth_type,
            "trust_read_only_hints": next_server.trust_read_only_hints,
            "tenant_context_header": next_server.tenant_context_header,
            "oauth_issuer": next_server.oauth_issuer,
            "oauth_client_id": next_server.oauth_client_id,
            "oauth_scopes": next_server.oauth_scopes,
            "oauth_resource": next_server.oauth_resource,
            "rewrite_secret": rewrite_secret,
            "oauth_client_secret_encrypted": secret_ciphertext,
            "endpoint_changed": endpoint_changed,
            "updated_at": utc_now_aware(),
        },
    )


async def retire_credentials_after_server_update(
    session: AsyncSession,
    server_id: str,
    current: McpServerRecord,
    next_server: McpServerRecord,
    *,
    oauth_resource_changed: bool,
) -> None:
    """Disable credentials the new auth type cannot use, and send OAuth grants for a changed resource to re-auth."""
    if next_server.auth_type != current.auth_type:
        await session.execute(
            sa.text("""
                        UPDATE mcp_credentials
                        SET status = 'disabled', updated_at = :updated_at
                        WHERE server_id = :server_id
                          AND status <> 'disabled'
                          AND (
                              auth_type <> :auth_type
                              OR (:auth_type = 'oauth' AND credential_scope <> 'user')
                              OR (:auth_type = 'static_headers' AND credential_scope <> 'tenant')
                              OR :auth_type = 'none'
                          )
                    """),
            {
                "server_id": server_id,
                "auth_type": next_server.auth_type,
                "updated_at": utc_now_aware(),
            },
        )
    if oauth_resource_changed:
        await session.execute(
            sa.text("""
                        UPDATE mcp_credentials
                        SET status = 'needs_reauth', updated_at = :updated_at
                        WHERE server_id = :server_id
                          AND auth_type = 'oauth' AND status IN ('active', 'pending_projection')
                    """),
            {"server_id": server_id, "updated_at": utc_now_aware()},
        )


OAUTH_FLOW_FAILURE_CLIENT_SETUP_CHANGED = "client_setup_changed"


async def require_reconnect_after_oauth_client_change(server_id: str, *, session: AsyncSession) -> None:
    """Stop every user grant and pending connect flow that was issued for the previous client."""
    now = utc_now_aware()
    await session.execute(
        sa.text("""
            UPDATE mcp_credentials
            SET status = 'needs_reauth', updated_at = :updated_at
            WHERE server_id = :server_id
              AND auth_type = 'oauth'
              AND credential_scope = 'user'
              AND status IN ('active', 'pending_projection')
        """),
        {"server_id": server_id, "updated_at": now},
    )
    await fail_pending_server_flows(
        session, server_id=server_id, reason=OAUTH_FLOW_FAILURE_CLIENT_SETUP_CHANGED, now=utc_now_aware()
    )
