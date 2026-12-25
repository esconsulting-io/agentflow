"""Explicit health checks for integration outages; never replay the failed tool operation."""

from __future__ import annotations

import asyncio
import uuid

from agentflow_core.connections.requirements import Connection
from agentflow_core.connections.store import default_user_connections
from agentflow_core.database.connection import get_database
from agentflow_core.execution.tool_runtime import build_tool_runtime_context
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.integrations.action_completion import IntegrationActionConflict
from agentflow_core.integrations.connection_binding import bind_tool_connections
from agentflow_core.integrations.failure_ledger import record_integration_success
from agentflow_core.integrations.mcp_projection_refresh import refresh_user_projection
from agentflow_core.integrations.states import (
    IntegrationEntryState,
    UnknownIntegrationEntry,
    resolve_integration_states,
)
from agentflow_core.mcp.credentials import headers_for_credential
from agentflow_core.mcp.service import McpService
from agentflow_core.mcp.token_refresh import oauth_token_needs_refresh, refresh_oauth_credential
from agentflow_core.mcp_contract import credential_scope_for_auth_type
from agentflow_core.provider_catalog.integrations import get_connection_provider
from agentflow_core.utils.db_session import session_scope, write_scope


async def retry_integration_entry(
    *, agent_id: str, entry_id: str, principal: AuthenticatedPrincipal
) -> IntegrationEntryState:
    if principal.principal_kind != "human" or principal.is_runtime_session:
        raise PermissionError("Integration retry requires a signed-in member")
    # Boundary: provider health checks run between these reads and the final write, never inside a transaction.
    async with session_scope(await get_database(), None) as session:
        try:
            [state] = await resolve_integration_states(
                session, principal=principal, agent_id=agent_id, entry_ids=[entry_id]
            )
        except UnknownIntegrationEntry as exc:
            raise LookupError("Integration entry was not found") from exc
    if state.state not in {"failed", "ready"}:
        raise IntegrationActionConflict("This integration needs a different action before it can be retried")
    entry = state.entry
    if entry.family == "connection":
        if entry.provider_id is None:
            raise IntegrationActionConflict("Connection entry has no provider")
        spec = get_connection_provider(entry.provider_id).connection
        if spec is None:
            raise IntegrationActionConflict("Connection provider has no account identity endpoint")
        async with session_scope(await get_database(), None) as session:
            records = await default_user_connections(
                session, owner_user_id=principal.user_id, provider_ids=(entry.provider_id,)
            )
        record = records.get(entry.provider_id)
        if record is None:
            raise IntegrationActionConflict("Connection is no longer available")
        runtime = build_tool_runtime_context(
            call_id=f"integration_health_{uuid.uuid4().hex}",
            agent_id=agent_id,
            user_id=principal.user_id,
            tenant_id=principal.tenant_name,
        )
        connections = await bind_tool_connections(
            tool_name="integration_health_check",
            requirements=(Connection(entry.provider_id, capabilities=record.granted_capabilities, owner="user"),),
            runtime=runtime,
        )
        try:
            await connections.client(entry.provider_id).json("GET", spec.account_identity.url, timeout=10)
        finally:
            await connections.aclose()
    else:
        if entry.server_id is None:
            raise IntegrationActionConflict("MCP server is not installed")
        server = await McpService.get_server(entry.server_id)
        if server is None or not server.available:
            raise IntegrationActionConflict("MCP server is no longer available")
        scope = credential_scope_for_auth_type(server.auth_type)
        credential = (
            await McpService.get_runtime_credential(
                server_id=server.id, credential_scope=scope, user_id=principal.user_id if scope == "user" else None
            )
            if scope is not None
            else None
        )
        if server.auth_type == "oauth":
            if credential is None:
                raise IntegrationActionConflict("Connect the MCP server before retrying")
            if oauth_token_needs_refresh(credential):
                credential = await refresh_oauth_credential(server=server, credential=credential, reason="health_check")
            async with asyncio.timeout(10):
                await refresh_user_projection(
                    server=server, credential=credential, tenant_id=principal.tenant_name, reason="health_check"
                )
        else:
            if scope is not None and credential is None:
                raise IntegrationActionConflict("MCP workspace credential is not configured")
            headers = (
                headers_for_credential(
                    credential,
                    credential_scope=scope,
                    supports_async=False,
                    tenant_id=principal.tenant_name,
                    tenant_context_header=server.tenant_context_header,
                )
                if credential is not None and scope is not None
                else ({server.tenant_context_header: principal.tenant_name} if server.tenant_context_header else {})
            )
            async with asyncio.timeout(10):
                discovery = await McpService.discover_url(server.endpoint_url, headers=headers)
            await McpService.update_server_catalog(server.id, discovery=discovery, expected_server=server)
    async with write_scope(await get_database(), None) as session:
        await record_integration_success(session, user_id=principal.user_id, entry_id=entry_id, agent_id=agent_id)
        [current] = await resolve_integration_states(
            session, principal=principal, agent_id=agent_id, entry_ids=[entry_id]
        )
    return current
