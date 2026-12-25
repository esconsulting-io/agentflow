"""MCP discovery, catalog import and credential projection orchestration."""

from __future__ import annotations

from fastapi import status

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.shared import get_agent_registry
from agentflow_core.database.connection import require_resolved_tenant_name
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.mcp.client import DiscoveredMcpTool, McpDiscoveryResult
from agentflow_core.mcp.credentials import McpCredentialRecord, headers_for_credential
from agentflow_core.mcp.errors import McpClientError, McpReauthRequiredError
from agentflow_core.mcp.notifications import McpServiceError
from agentflow_core.mcp.service import McpService
from agentflow_core.mcp.token_refresh import oauth_token_needs_refresh, refresh_oauth_credential
from agentflow_core.mcp_contract import (
    CredentialScope,
    McpServerRecord,
    credential_scope_for_auth_type,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.prompts.block_registry import invalidate_prompt_block_cache
from agentflow_core.security.redaction import exception_log_data, redact_text
from agentflow_core.tools.registry import tool_registry

logger = get_logger()


def invalidate_tool_registry_after_committed_mcp_mutation(operation: str) -> None:
    try:
        tool_registry.invalidate_tenant_state()

        invalidate_prompt_block_cache("integration_directory", tenant_id=require_resolved_tenant_name())
    except Exception as exc:
        logger.error(
            "Failed to invalidate tool registry tenant state after committed MCP change",
            event="mcp.tool_registry_invalidation_failed",
            data={"operation": operation, **exception_log_data(exc)},
            exc_info=True,
        )
        raise ApiError(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            ErrorCode.TOOL_REGISTRY_INVALIDATION_FAILED,
            "The MCP change was saved but the tool registry could not be refreshed.",
        ) from exc


async def _invalidate_mcp_catalog_caches(server_id: str) -> None:
    tool_registry.invalidate_tenant_state()
    try:
        await get_agent_registry().invalidate_cache()
    except Exception as exc:  # noqa: BLE001 - cache refresh is best-effort, never fatal
        logger.warning(
            f"Auto-provision could not invalidate the agent cache: {redact_text(str(exc))}",
            event="mcp.auto_provision_agent_cache_invalidation_failed",
            data={"server_id": server_id},
            exc_info=True,
        )


async def _import_mcp_discovery(
    *,
    server: McpServerRecord,
    actor_user_id: str,
) -> list[str]:
    provisioned = await McpService.import_catalog_tools(
        server=server,
        created_by_user_id=actor_user_id,
    )
    if provisioned:
        await _invalidate_mcp_catalog_caches(server.id)
        logger.info(
            f"Imported {len(provisioned)} MCP tool(s) from server {server.name!r} into the catalog",
            event="mcp.auto_provision",
            data={"server_id": server.id, "tool_count": len(provisioned)},
        )
    return provisioned


def _stored_catalog_discovery(server: McpServerRecord) -> McpDiscoveryResult | None:
    catalog = server.last_catalog
    if not isinstance(catalog, dict):
        return None
    raw_tools = catalog.get("tools")
    server_name = catalog.get("server_name")
    protocol_version = catalog.get("protocol_version")
    catalog_digest = catalog.get("catalog_digest")
    server_version = catalog.get("server_version")
    if (
        not isinstance(raw_tools, list)
        or "server_name" not in catalog
        or (server_name is not None and not isinstance(server_name, str))
        or not isinstance(protocol_version, str)
        or not isinstance(catalog_digest, str)
        or (server_version is not None and not isinstance(server_version, str))
    ):
        return None

    tools: list[DiscoveredMcpTool] = []
    for entry in raw_tools:
        if not isinstance(entry, dict):
            return None
        remote_tool_name = entry.get("remote_tool_name")
        title = entry.get("title")
        description = entry.get("description")
        input_schema = entry.get("input_schema")
        output_schema = entry.get("output_schema")
        tool_digest = entry.get("tool_digest")
        if (
            not isinstance(remote_tool_name, str)
            or (title is not None and not isinstance(title, str))
            or (description is not None and not isinstance(description, str))
            or not isinstance(input_schema, dict)
            or (output_schema is not None and not isinstance(output_schema, dict))
            or not isinstance(tool_digest, str)
        ):
            return None
        tools.append(
            DiscoveredMcpTool(
                remote_tool_name=remote_tool_name,
                title=title,
                description=description,
                input_schema=input_schema,
                output_schema=output_schema,
                digest=tool_digest,
                annotations=entry.get("annotations"),
            )
        )
    return McpDiscoveryResult(
        server_name=server_name,
        server_version=server_version,
        protocol_version=protocol_version,
        tools=tools,
        catalog_digest=catalog_digest,
    )


async def _import_existing_mcp_catalog_after_server_save(
    *,
    server: McpServerRecord,
    current_user: AuthenticatedPrincipal,
) -> list[str]:
    """Best-effort provisioning for a saved server that is already connected.

    Server create/update only writes metadata and should not perform a remote
    connection. When the server already has a stored catalog plus an active
    credential, though, a save is enough information to repair an empty Imported
    state without overriding existing imported tools.
    """

    invalidate_prompt_block_cache("integration_directory", tenant_id=require_resolved_tenant_name())

    if not server.available:
        return []
    discovery = _stored_catalog_discovery(server)
    if discovery is None:
        return []
    credential_scope = credential_scope_for_auth_type(server.auth_type)
    user_id = current_user.user_id if credential_scope == "user" else None
    try:
        if credential_scope is not None:
            credential = await McpService.get_runtime_credential(
                server_id=server.id,
                credential_scope=credential_scope,
                user_id=user_id,
            )
            if credential is None or credential.status != "active":
                return []
        return await _import_mcp_discovery(
            server=server,
            actor_user_id=current_user.user_id,
        )
    except Exception as exc:  # noqa: BLE001 - the server save already committed
        logger.warning(
            f"Best-effort MCP auto-provision after server save failed: {redact_text(str(exc))}",
            event="mcp.auto_provision_after_server_save_failed",
            data={"server_id": server.id, "credential_scope": credential_scope},
            exc_info=True,
        )
        return []


async def _refresh_mcp_catalog_after_credential_change(
    *,
    server_id: str,
    credential: McpCredentialRecord,
    tenant_id: str | None,
    actor_user_id: str,
) -> None:
    """Refresh MCP visibility after a credential becomes usable.

    User OAuth grants add neutral definitions and replace only that user's observed
    access projection. Tenant-owned credentials may perform authoritative shared
    catalog reconciliation and import new catalog tools without agent assignment.

    Post-commit best-effort: the credential write already committed, so every failure here
    is swallowed and logged rather than turned into a 5xx. ``CancelledError`` (a
    ``BaseException``) still propagates so request cancellation is honored. A 401 flips an
    oauth credential to ``needs_reauth`` to mirror the manual discovery path. Only brand-new
    catalog tools are provisioned, so admin enable/assign overrides on already-imported
    tools survive a tenant credential change.
    """
    if credential.status != "active":
        return
    try:
        server = await McpService.get_server(server_id)
        if server is None:
            return
        headers = headers_for_credential(
            credential,
            credential_scope=credential.credential_scope,
            supports_async=False,
            tenant_id=tenant_id,
            tenant_context_header=server.tenant_context_header,
        )
        if credential.auth_type == "oauth" and credential.user_id is not None:
            if credential.oauth_grant_id is None:
                raise McpServiceError("OAuth credential is missing its grant identity")
            await McpService.discover_user_tools(
                server.id,
                user_id=credential.user_id,
                credential_grant_id=credential.oauth_grant_id,
                headers=headers,
            )
            await _import_mcp_discovery(
                server=server,
                actor_user_id=actor_user_id,
            )
            return
        await McpService.discover_server(server.id, headers=headers)
        await _import_mcp_discovery(
            server=server,
            actor_user_id=actor_user_id,
        )
    except Exception as exc:  # noqa: BLE001 - post-commit best-effort must swallow every failure
        # A credential write already succeeded, so provisioning failure must never turn it
        # into a 5xx. CancelledError (BaseException) still propagates so cancellation is honored.
        if isinstance(exc, McpClientError) and credential.auth_type == "oauth" and exc.status_code == 401:
            await _flag_credential_needs_reauth_best_effort(server_id=server_id, credential=credential)
        logger.warning(
            f"Best-effort MCP auto-provision after credential change failed: {redact_text(str(exc))}",
            event="mcp.auto_provision_failed",
            data={
                "server_id": server_id,
                "credential_id": credential.id,
                "credential_scope": credential.credential_scope,
            },
            exc_info=True,
        )


async def _flag_credential_needs_reauth_best_effort(
    *,
    server_id: str,
    credential: McpCredentialRecord,
) -> None:
    try:
        if credential.oauth_grant_id is None:
            raise McpServiceError("OAuth credential is missing its grant identity")
        await McpService.set_oauth_grant_needs_reauth(
            server_id=server_id,
            credential_id=credential.id,
            oauth_grant_id=credential.oauth_grant_id,
        )
    except Exception as exc:  # noqa: BLE001 - reauth flagging is itself best-effort
        logger.warning(
            f"Failed to flag MCP credential needs_reauth during best-effort provisioning: {redact_text(str(exc))}",
            event="mcp.auto_provision_reauth_flag_failed",
            data={
                "server_id": server_id,
                "credential_id": credential.id,
                "credential_scope": credential.credential_scope,
            },
            exc_info=True,
        )


async def _discover(
    *, server: McpServerRecord, credential_scope: CredentialScope | None, current_user: AuthenticatedPrincipal
) -> McpDiscoveryResult:
    """Run remote discovery; an OAuth 401 marks the grant ``needs_reauth`` and raises ``McpReauthRequiredError``."""
    credential: McpCredentialRecord | None = None
    user_id = current_user.user_id if credential_scope == "user" else None
    if server.auth_type == "none":
        headers: dict[str, str] = {}
        if server.tenant_context_header:
            headers[server.tenant_context_header] = current_user.tenant_name
    else:
        assert credential_scope is not None
        credential = await McpService.get_runtime_credential(
            server_id=server.id, credential_scope=credential_scope, user_id=user_id
        )
        if credential is None:
            raise McpServiceError(f"MCP {credential_scope} credential is not configured for server '{server.name}'")
        if credential.auth_type == "oauth" and credential.status == "needs_reauth":
            raise McpReauthRequiredError(
                server_id=server.id, server_name=server.name, credential_scope=credential.credential_scope
            )
        if credential.auth_type == "oauth" and oauth_token_needs_refresh(credential):
            credential = await refresh_oauth_credential(
                server=server, credential=credential, reason="discover_pre_call"
            )
        headers = headers_for_credential(
            credential,
            credential_scope=credential_scope,
            supports_async=False,
            tenant_id=current_user.tenant_name,
            tenant_context_header=server.tenant_context_header,
        )
    try:
        if credential is not None and credential.auth_type == "oauth" and user_id is not None:
            if credential.oauth_grant_id is None:
                raise McpServiceError("OAuth credential is missing its grant identity")
            return await McpService.discover_user_tools(
                server.id, user_id=user_id, credential_grant_id=credential.oauth_grant_id, headers=headers
            )
        return await McpService.discover_server(server.id, headers=headers)
    except McpClientError as exc:
        # A 401 on an OAuth credential is a dead token; a 403 is a permission decision and stays a client error.
        if credential is not None and credential.auth_type == "oauth" and exc.status_code == 401:
            if credential.oauth_grant_id is None:
                raise McpServiceError("OAuth credential is missing its grant identity") from exc
            marked = await McpService.set_oauth_grant_needs_reauth(
                server_id=server.id, credential_id=credential.id, oauth_grant_id=credential.oauth_grant_id
            )
            if not marked:
                raise
            raise McpReauthRequiredError(
                server_id=server.id, server_name=server.name, credential_scope=credential.credential_scope
            ) from exc
        raise
