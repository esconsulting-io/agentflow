"""MCP server catalog, credential, OAuth connection, discovery, and tool import routes (``/mcp-servers``).

``oauth_callback_router`` serves the OAuth provider redirect target, ``GET /mcp/oauth/callback``.

MCP servers are workspace connections. Explicit add-to-agent actions live in integration_assignments.
Errors use structured ApiError bodies; OAuth routes are composed from mcp_server_oauth.
"""

from __future__ import annotations

from dataclasses import replace
from typing import Annotated, cast
from uuid import UUID

from fastapi import APIRouter, Path, Query, Response, status

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import RESOURCE_ACCESS, authorize, resource_writer
from agentflow_core.app.endpoints.mcp_server_contracts import (
    _MCP_ADMIN_MACHINE_SCOPES,
    _MCP_ADMIN_MESSAGE,
    CatalogIdPath,
    CurrentUser,
    McpCatalogEntry,
    McpCredential,
    McpCredentialSummary,
    McpCredentialUpsertRequest,
    McpDiscoveredTool,
    McpDiscovery,
    McpImportedTool,
    McpServer,
    McpServerCreateRequest,
    McpServerIdPath,
    McpServerUpdateRequest,
    McpToolImportRequest,
    _is_mcp_admin,
    _load_server,
    _permission_denied,
    _require_mcp_admin,
    _require_mcp_oauth_configuration,
    _require_user_principal,
    _server_invalid,
    _server_not_found,
)
from agentflow_core.app.endpoints.mcp_server_oauth import oauth_callback_router, router as _oauth_router
from agentflow_core.app.endpoints.mcp_server_provisioning import (
    _discover,
    _import_existing_mcp_catalog_after_server_save,
    _import_mcp_discovery,
    _invalidate_mcp_catalog_caches,
    _refresh_mcp_catalog_after_credential_change,
    invalidate_tool_registry_after_committed_mcp_mutation,
)
from agentflow_core.catalog_exposure import is_tool_exposed_in_catalog
from agentflow_core.database.catalog_locks import acquire_locks
from agentflow_core.database.connection import get_database
from agentflow_core.database.errors import ConstraintViolation
from agentflow_core.database.session import DbSession
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.mcp.client import McpDiscoveryResult
from agentflow_core.mcp.credentials import McpCredentialRecord, McpCredentialSummaryRecord
from agentflow_core.mcp.errors import McpClientError, McpTokenRefreshError
from agentflow_core.mcp.notifications import McpServiceError
from agentflow_core.mcp.oauth_flow import (
    revoke_oauth_credentials,
)
from agentflow_core.mcp.service import McpService, McpToolAlreadyImportedError
from agentflow_core.mcp.token_refresh import oauth_refresh_lock_key
from agentflow_core.mcp_contract import (
    McpServerRecord,
    McpServerSummaryRecord,
    build_agentflow_tool_name,
    credential_scope_for_auth_type,
    index_imported_mcp_tools,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.provider_catalog.directory import record_catalog_install
from agentflow_core.provider_catalog.mcp_catalog import (
    McpCatalogManifest,
    get_mcp_catalog_manifest,
    list_mcp_catalog_manifests,
)
from agentflow_core.security.redaction import redact_text
from agentflow_core.utils.db_session import session_scope, write_scope

router = APIRouter(tags=["mcp-servers"])
logger = get_logger()

# MCP server definition writes: agent-resource admin; machine tokens also need tools:write or an admin scope (SEC-2).
McpAdmin = Annotated[
    AuthenticatedPrincipal,
    authorize(resource_writer("tools:write", *_MCP_ADMIN_MACHINE_SCOPES), detail=_MCP_ADMIN_MESSAGE),
]


# OAuth credentials are created only by the OAuth connection flow.


def _catalog_tool_count(server: McpServerSummaryRecord) -> int:
    if server.catalog_tool_count is None:
        raise ValueError("MCP catalog count was not projected for this response")
    return server.catalog_tool_count


def _catalog_response(manifest: McpCatalogManifest) -> McpCatalogEntry:
    return McpCatalogEntry(
        catalog_id=manifest.catalog_id,
        display_name=manifest.display_name,
        category=manifest.category,
        description=manifest.description,
        status=manifest.status,
        status_reason=manifest.status_reason,
        source_urls=list(manifest.source_urls),
        transport=manifest.transport,
        auth_type=manifest.auth_type,
        endpoint_url=manifest.endpoint_url,
        server_name=manifest.server_name,
        icon=manifest.icon,
        next_action=manifest.next_action,
        installable=manifest.installable,
        risk_tier=manifest.risk_tier,
        read_write_notes=manifest.read_write_notes,
        supports_secretless_discovery=manifest.supports_secretless_discovery,
        supports_secretless_oauth_metadata=manifest.supports_secretless_oauth_metadata,
        validation_notes=manifest.validation_notes,
    )


def _visible_catalog_manifest(catalog_id: str) -> McpCatalogManifest:
    manifest = get_mcp_catalog_manifest(catalog_id)
    if manifest is None or not manifest.installable:
        raise ApiError(
            status.HTTP_404_NOT_FOUND,
            ErrorCode.MCP_CATALOG_ENTRY_NOT_FOUND,
            f"MCP catalog entry '{catalog_id}' not found.",
            {"catalog_id": catalog_id},
        )
    return manifest


def _credential_summary_response(
    credential: McpCredentialRecord | McpCredentialSummaryRecord,
) -> McpCredentialSummary:
    return McpCredentialSummary(
        credential_scope=credential.credential_scope,
        user_id=credential.user_id,
        auth_type=credential.auth_type,
        status=credential.status,
        background_safe=credential.background_safe,
        refreshable=credential.refreshable,
    )


def _credential_response(credential: McpCredentialRecord) -> McpCredential:
    return McpCredential(
        id=credential.id,
        server_id=credential.server_id,
        credential_scope=credential.credential_scope,
        user_id=credential.user_id,
        auth_type=credential.auth_type,
        status=credential.status,
        needs_reauth=credential.status == "needs_reauth",
        background_safe=credential.background_safe,
        refreshable=credential.refreshable,
        token_expires_at=credential.token_expires_at,
        created_at=credential.created_at,
        updated_at=credential.updated_at,
    )


def _server_response(
    server: McpServerSummaryRecord,
    *,
    imported_tool_count: int,
    credentials: list[McpCredentialSummary],
) -> McpServer:
    return McpServer(
        id=server.id,
        name=server.name,
        display_name=server.display_name,
        description=server.description,
        icon=server.icon,
        endpoint_url=server.endpoint_url,
        available=server.available,
        auth_type=server.auth_type,
        trust_read_only_hints=server.trust_read_only_hints,
        tenant_context_header=server.tenant_context_header,
        oauth_issuer=server.oauth_issuer,
        oauth_client_id=server.oauth_client_id,
        oauth_scopes=server.oauth_scopes,
        oauth_resource=server.oauth_resource,
        has_oauth_client_secret=server.has_oauth_client_secret,
        catalog_digest=server.catalog_digest,
        last_discovered_at=server.last_discovered_at,
        catalog_tool_count=_catalog_tool_count(server),
        imported_tool_count=imported_tool_count,
        credentials=credentials,
    )


# The installable MCP catalog (code-defined manifests) and the tenant's MCP servers (a configuration catalog).
MCP_CATALOG_LIST_LIMIT = 200
MCP_SERVER_LIST_LIMIT = 200
# Every tenant and user credential of one server (one user credential per member, so it grows with the team).
MCP_CREDENTIAL_LIST_LIMIT = 500
# The caller's own user credential for one server: zero or one.
MCP_SELF_CREDENTIAL_LIST_LIMIT = 10


async def _list_server_responses(
    current_user: AuthenticatedPrincipal,
    *,
    server_id: str | None = None,
    name: str | None = None,
    include_unavailable: bool,
    limit: int | None = None,
    session: DbSession | None = None,
) -> list[McpServer]:
    """Servers with imported tool counts and visible credentials, read in one session with batched lookups."""
    async with session_scope(await get_database(), session) as scoped:
        servers = await McpService.list_server_summaries(
            server_id=server_id, name=name, include_unavailable=include_unavailable, limit=limit, session=scoped
        )
        server_ids = [server.id for server in servers]
        imported_tool_counts = await McpService.count_imported_tools_by_server(server_ids, session=scoped)
        credential_summaries = await McpService.list_visible_credential_summaries_by_server(
            server_ids=server_ids,
            user_id=current_user.user_id or None,
            session=scoped,
        )
    return [
        _server_response(
            server,
            imported_tool_count=imported_tool_counts[server.id],
            credentials=[_credential_summary_response(summary) for summary in credential_summaries[server.id]],
        )
        for server in servers
    ]


async def _server_detail(server_id: UUID | str, current_user: AuthenticatedPrincipal) -> McpServer:
    servers = await _list_server_responses(current_user, server_id=str(server_id), include_unavailable=True)
    if not servers:
        raise _server_not_found(server_id)
    return servers[0]


async def _discovery_response(discovery: McpDiscoveryResult, *, server: McpServerRecord) -> McpDiscovery:
    imported_tools = await McpService.list_imported_tools(server.id)
    imported_by_remote_name = index_imported_mcp_tools(imported_tools)
    tool_responses: list[McpDiscoveredTool] = []
    for tool in discovery.tools:
        imported = imported_by_remote_name.get(tool.remote_tool_name)
        imported_tool = imported.tool if imported else None
        agentflow_tool_name = (
            imported_tool.name
            if imported_tool is not None
            else build_agentflow_tool_name(server_name=server.name, remote_tool_name=tool.remote_tool_name)
        )
        if not is_tool_exposed_in_catalog(agentflow_tool_name):
            continue
        tool_responses.append(
            McpDiscoveredTool(
                remote_tool_name=tool.remote_tool_name,
                title=tool.title,
                description=tool.description,
                input_schema=tool.input_schema,
                output_schema=tool.output_schema,
                tool_digest=tool.digest,
                imported_tool_id=imported_tool.id if imported_tool else None,
                imported_tool_name=imported_tool.name if imported_tool else None,
                imported_available=imported_tool.available if imported_tool else False,
                catalog_status=imported.mcp.catalog_status if imported else None,
                annotations=tool.annotations,
            )
        )
    return McpDiscovery(
        server_name=discovery.server_name,
        server_version=discovery.server_version,
        protocol_version=discovery.protocol_version,
        catalog_digest=discovery.catalog_digest,
        tools=tool_responses,
    )


@router.get(
    "/mcp-servers/catalog",
    response_model=list[McpCatalogEntry],
    summary="List installable MCP catalog entries",
    responses=api_error_responses(403),
)
async def list_mcp_catalog(
    current_user: CurrentUser,
    limit: Annotated[
        int, Query(ge=1, le=MCP_CATALOG_LIST_LIMIT, description="Most catalog entries to return")
    ] = MCP_CATALOG_LIST_LIMIT,
) -> list[McpCatalogEntry]:
    await _require_mcp_admin(current_user)
    # The catalog is code-defined manifests, so the cap applies to the installable entries.
    return [_catalog_response(manifest) for manifest in list_mcp_catalog_manifests() if manifest.installable][:limit]


@router.post(
    "/mcp-servers/catalog/{catalog_id}/install",
    response_model=McpServer,
    summary="Install a catalog entry as an MCP server",
    responses=api_error_responses(403, 404, 409, 422),
)
async def install_mcp_catalog_entry(catalog_id: CatalogIdPath, current_user: McpAdmin) -> McpServer:
    """Install defaults; reinstall refreshes presentation and fills unset OAuth defaults."""
    manifest = _visible_catalog_manifest(catalog_id)
    if manifest.endpoint_url is None or manifest.server_name is None or manifest.auth_type is None:
        raise ValueError(f"Installable MCP catalog entry '{catalog_id}' is missing install metadata")
    if manifest.auth_type == "oauth":
        _require_mcp_oauth_configuration(current_user.tenant_name)
    existing = await McpService.list_server_summaries(name=manifest.server_name, include_unavailable=True)
    try:
        async with write_scope(await get_database(), None) as session:
            if not existing:
                server = await McpService.create_server(
                    audit_principal=current_user,
                    session=session,
                    name=manifest.server_name,
                    display_name=manifest.display_name,
                    description=manifest.description,
                    icon=manifest.icon,
                    endpoint_url=manifest.endpoint_url,
                    auth_type=manifest.auth_type,
                    tenant_context_header=manifest.tenant_context_header,
                    oauth_issuer=manifest.oauth_issuer,
                    oauth_scopes=manifest.oauth_scopes,
                )
            else:
                current = existing[0]
                updated = await McpService.update_server(
                    current.id,
                    oauth_issuer=(
                        manifest.oauth_issuer
                        if current.auth_type == "oauth" and current.oauth_issuer is None
                        else current.oauth_issuer
                    ),
                    oauth_scopes=(
                        manifest.oauth_scopes
                        if current.auth_type == "oauth" and current.oauth_scopes is None
                        else current.oauth_scopes
                    ),
                    audit_principal=current_user,
                    session=session,
                    display_name=manifest.display_name,
                    description=manifest.description,
                    icon=manifest.icon,
                )
                if updated is None:
                    raise _server_not_found(existing[0].id)
                server = updated
            await record_catalog_install(server_id=server.id, catalog_id=catalog_id, session=session)
            server = replace(server, catalog_id=catalog_id if server.endpoint_url == manifest.endpoint_url else None)
    except ConstraintViolation as exc:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.MCP_SERVER_NAME_TAKEN,
            f"MCP server '{manifest.server_name}' already exists.",
        ) from exc
    except McpServiceError as exc:
        raise _server_invalid(exc) from exc

    provisioned = await _import_existing_mcp_catalog_after_server_save(server=server, current_user=current_user)
    if not provisioned:
        invalidate_tool_registry_after_committed_mcp_mutation("mcp catalog install")
    return await _server_detail(server.id, current_user)


@router.get(
    "/mcp-servers",
    response_model=list[McpServer],
    summary="List MCP servers",
    responses=api_error_responses(403),
)
async def list_mcp_servers(
    current_user: CurrentUser,
    include_unavailable: Annotated[bool, Query(description="Include servers that are not available")] = False,
    name: Annotated[str | None, Query(description="Only the server with this slug")] = None,
    limit: Annotated[
        int, Query(ge=1, le=MCP_SERVER_LIST_LIMIT, description="Most servers to return, newest first")
    ] = MCP_SERVER_LIST_LIMIT,
) -> list[McpServer]:
    await _require_mcp_admin(current_user)
    return await _list_server_responses(current_user, name=name, include_unavailable=include_unavailable, limit=limit)


@router.post(
    "/mcp-servers",
    response_model=McpServer,
    status_code=status.HTTP_201_CREATED,
    summary="Create an MCP server",
    responses=api_error_responses(403, 409, 422, 503),
)
async def create_mcp_server(request: McpServerCreateRequest, current_user: McpAdmin) -> McpServer:
    if request.auth_type == "oauth":
        _require_mcp_oauth_configuration(current_user.tenant_name)
    try:
        server = await McpService.create_server(
            audit_principal=current_user,
            name=request.name,
            display_name=request.display_name,
            description=request.description,
            icon=request.icon,
            endpoint_url=request.endpoint_url,
            auth_type=request.auth_type,
            trust_read_only_hints=request.trust_read_only_hints,
            tenant_context_header=request.tenant_context_header,
            oauth_issuer=request.oauth_issuer,
            oauth_client_id=request.oauth_client_id,
            oauth_client_secret=request.oauth_client_secret,
            oauth_scopes=request.oauth_scopes,
            oauth_resource=request.oauth_resource,
        )
    except ConstraintViolation as exc:
        raise ApiError(
            status.HTTP_409_CONFLICT, ErrorCode.MCP_SERVER_NAME_TAKEN, f"MCP server '{request.name}' already exists."
        ) from exc
    except McpServiceError as exc:
        raise _server_invalid(exc) from exc
    return await _server_detail(server.id, current_user)


@router.get(
    "/mcp-servers/{mcp_server_id}",
    response_model=McpServer,
    summary="Get an MCP server",
    responses=api_error_responses(403, 404),
)
async def get_mcp_server(mcp_server_id: McpServerIdPath, current_user: CurrentUser) -> McpServer:
    await _require_mcp_admin(current_user)
    return await _server_detail(mcp_server_id, current_user)


@router.patch(
    "/mcp-servers/{mcp_server_id}",
    response_model=McpServer,
    summary="Update an MCP server",
    responses=api_error_responses(403, 404, 422, 503),
)
async def update_mcp_server(
    mcp_server_id: McpServerIdPath, request: McpServerUpdateRequest, current_user: McpAdmin
) -> McpServer:
    if request.auth_type == "oauth":
        _require_mcp_oauth_configuration(current_user.tenant_name)
    await _load_server(mcp_server_id)
    try:
        server = await McpService.update_server(
            str(mcp_server_id),
            audit_principal=current_user,
            **{field: getattr(request, field) for field in request.model_fields_set},
        )
    except McpServiceError as exc:
        raise _server_invalid(exc) from exc
    if server is None:
        raise _server_not_found(mcp_server_id)
    provisioned = await _import_existing_mcp_catalog_after_server_save(server=server, current_user=current_user)
    if not provisioned:
        invalidate_tool_registry_after_committed_mcp_mutation("mcp server update")
    return await _server_detail(server.id, current_user)


@router.delete(
    "/mcp-servers/{mcp_server_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Delete an MCP server and its imported tools",
    responses=api_error_responses(403, 404, 422),
)
async def delete_mcp_server(mcp_server_id: McpServerIdPath, current_user: McpAdmin) -> Response:
    server = await _load_server(mcp_server_id)
    try:
        async with write_scope(await get_database(), None) as raw_session:
            session = cast(DbSession, raw_session)
            locked_server = await McpService.get_server(server.id, session=session, for_update=True)
            if locked_server is None:
                raise _server_not_found(mcp_server_id)
            credentials = await McpService.list_credentials(
                server_id=server.id, user_id=None, include_all_user_credentials=True, session=session
            )
            await acquire_locks(session, [oauth_refresh_lock_key(credential) for credential in credentials])
            credentials = await McpService.list_credentials(
                server_id=server.id, user_id=None, include_all_user_credentials=True, session=session
            )
            deleted_tool_count = await McpService.delete_server(
                server.id, audit_principal=current_user, session=session
            )
    except McpServiceError as exc:
        raise _server_invalid(exc) from exc
    if deleted_tool_count is None:
        raise _server_not_found(mcp_server_id)
    invalidate_tool_registry_after_committed_mcp_mutation("mcp server delete")
    revocation = await revoke_oauth_credentials(server, credentials)
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers={"Mcp-Revocation-Status": revocation})


@router.post(
    "/mcp-servers/{mcp_server_id}/credentials",
    response_model=McpCredential,
    summary="Create or replace a credential for the server",
    responses=api_error_responses(403, 404, 422),
    dependencies=[authorize(RESOURCE_ACCESS)],
)
async def upsert_mcp_credential(
    mcp_server_id: McpServerIdPath, request: McpCredentialUpsertRequest, current_user: CurrentUser
) -> McpCredential:
    """Tenant credentials require an MCP admin; user credentials belong to the calling user."""
    if request.credential_scope == "tenant":
        await _require_mcp_admin(current_user)
        user_id = None
    else:
        _require_user_principal(current_user, "User MCP credentials require a user principal.")
        user_id = current_user.user_id
    await _load_server(mcp_server_id)
    try:
        credential = await McpService.upsert_credential(
            server_id=str(mcp_server_id),
            credential_scope=request.credential_scope,
            user_id=user_id,
            auth_type=request.auth_type,
            payload=request.payload,
            background_safe=request.background_safe,
            refreshable=request.refreshable,
        )
    except McpServiceError as exc:
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.MCP_CREDENTIAL_INVALID, redact_text(str(exc))
        ) from exc
    await _refresh_mcp_catalog_after_credential_change(
        server_id=str(mcp_server_id),
        credential=credential,
        tenant_id=current_user.tenant_name,
        actor_user_id=current_user.user_id,
    )
    return _credential_response(credential)


@router.get(
    "/mcp-servers/{mcp_server_id}/credentials",
    response_model=list[McpCredential],
    summary="List every credential for the server",
    responses=api_error_responses(403, 404),
)
async def list_mcp_credentials(
    mcp_server_id: McpServerIdPath,
    current_user: CurrentUser,
    limit: Annotated[
        int,
        Query(ge=1, le=MCP_CREDENTIAL_LIST_LIMIT, description="Most credentials to return: tenant first, newest first"),
    ] = MCP_CREDENTIAL_LIST_LIMIT,
) -> list[McpCredential]:
    await _require_mcp_admin(current_user)
    await _load_server(mcp_server_id)
    credentials = await McpService.list_credentials(
        server_id=str(mcp_server_id), user_id=None, include_all_user_credentials=True, limit=limit
    )
    return [_credential_response(credential) for credential in credentials]


@router.get(
    "/mcp-servers/{mcp_server_id}/credentials/self",
    response_model=list[McpCredential],
    summary="List the caller's own credentials for the server",
    responses=api_error_responses(403, 404),
)
async def list_self_mcp_credentials(
    mcp_server_id: McpServerIdPath,
    current_user: CurrentUser,
    limit: Annotated[
        int, Query(ge=1, le=MCP_SELF_CREDENTIAL_LIST_LIMIT, description="Most credentials to return")
    ] = MCP_SELF_CREDENTIAL_LIST_LIMIT,
) -> list[McpCredential]:
    """The caller's own user-scoped credential (zero or one), so the owning user can see and revoke a grant."""
    _require_user_principal(current_user, "User MCP credentials require a user principal.")
    await _load_server(mcp_server_id)
    user_id = current_user.user_id
    credentials = await McpService.list_credentials(server_id=str(mcp_server_id), user_id=user_id)
    return [
        _credential_response(credential)
        for credential in credentials
        if credential.credential_scope == "user" and credential.user_id == user_id
    ][:limit]


@router.delete(
    "/mcp-servers/{mcp_server_id}/credentials/{credential_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Delete a credential",
    responses=api_error_responses(403, 404),
    dependencies=[authorize(RESOURCE_ACCESS)],
)
async def delete_mcp_credential(
    mcp_server_id: McpServerIdPath,
    credential_id: Annotated[UUID, Path(description="The credential id")],
    current_user: CurrentUser,
) -> Response:
    """MCP admins delete any credential; other users delete only their own user-scoped credential."""
    is_admin = await _is_mcp_admin(current_user)
    if not is_admin:
        _require_user_principal(current_user, "User MCP credential changes require a user principal.")
    server = await _load_server(mcp_server_id)
    credential = await McpService.get_credential(
        server_id=str(mcp_server_id),
        credential_id=str(credential_id),
        user_id=None if is_admin else current_user.user_id,
        include_all_user_credentials=is_admin,
    )
    if credential is None:
        raise ApiError(
            status.HTTP_404_NOT_FOUND,
            ErrorCode.MCP_CREDENTIAL_NOT_FOUND,
            f"MCP credential '{credential_id}' not found.",
            {"credential_id": str(credential_id)},
        )
    if not is_admin and (credential.credential_scope != "user" or credential.user_id != current_user.user_id):
        raise _permission_denied("Only tenant admins can delete tenant MCP credentials.")
    async with write_scope(await get_database(), None) as raw_session:
        session = cast(DbSession, raw_session)
        await acquire_locks(session, [oauth_refresh_lock_key(credential)])
        current = await McpService.get_credential(
            server_id=server.id,
            credential_id=credential.id,
            user_id=None if is_admin else current_user.user_id,
            include_all_user_credentials=is_admin,
            session=session,
        )
        if current is None:
            raise ApiError(
                status.HTTP_404_NOT_FOUND, ErrorCode.MCP_CREDENTIAL_NOT_FOUND, "MCP credential was already deleted."
            )
        credential = current
        await McpService.delete_credential(server_id=server.id, credential_id=credential.id, session=session)
    revocation = await revoke_oauth_credentials(server, [credential])
    if revocation == "failed":
        logger.warning(
            "MCP provider token revocation failed",
            event="mcp.oauth.revocation_failed",
            data={"server_id": str(mcp_server_id), "credential_id": credential.id},
        )
    return Response(status_code=status.HTTP_204_NO_CONTENT, headers={"Mcp-Revocation-Status": revocation})


@router.post(
    "/mcp-servers/{mcp_server_id}/test",
    response_model=McpDiscovery,
    summary="Connect to the server and refresh its tool catalog",
    responses=api_error_responses(403, 404, 409, 422),
    openapi_extra={"x-agentflow-heavy-route": True},
)
async def test_mcp_server(mcp_server_id: McpServerIdPath, current_user: McpAdmin) -> McpDiscovery:
    """Discover the server's tools with its default credential, importing catalog tools that are new."""
    server = await _load_server(mcp_server_id)
    credential_scope = credential_scope_for_auth_type(server.auth_type)
    if credential_scope == "user":
        _require_user_principal(current_user, "User MCP discovery requires a user principal.")
    try:
        discovery = await _discover(server=server, credential_scope=credential_scope, current_user=current_user)
    except (McpTokenRefreshError, McpClientError, McpServiceError) as exc:
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.MCP_DISCOVERY_FAILED, redact_text(str(exc))
        ) from exc
    provisioned = await _import_mcp_discovery(
        server=server,
        actor_user_id=current_user.user_id,
    )
    if not provisioned:
        await _invalidate_mcp_catalog_caches(server.id)
    return await _discovery_response(discovery, server=server)


@router.post(
    "/mcp-servers/{mcp_server_id}/import-tools",
    response_model=McpImportedTool,
    status_code=status.HTTP_201_CREATED,
    summary="Import one tool from the server's discovered catalog",
    responses=api_error_responses(403, 404, 409, 422),
)
async def import_mcp_tool(
    mcp_server_id: McpServerIdPath, request: McpToolImportRequest, current_user: McpAdmin
) -> McpImportedTool:
    await _load_server(mcp_server_id)
    try:
        tool_data = await McpService.import_tool(
            server_id=str(mcp_server_id),
            remote_tool_name=request.remote_tool_name,
            created_by_user_id=current_user.user_id,
            catalog_status="active",
        )
    except (ConstraintViolation, McpToolAlreadyImportedError) as exc:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            ErrorCode.MCP_TOOL_ALREADY_IMPORTED,
            f"MCP tool '{request.remote_tool_name}' is already imported.",
        ) from exc
    except McpServiceError as exc:
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.MCP_TOOL_IMPORT_INVALID, redact_text(str(exc))
        ) from exc
    invalidate_tool_registry_after_committed_mcp_mutation("mcp tool import")
    if tool_data.source != "mcp_server":
        raise ValueError(f"MCP tool import returned source {tool_data.source!r}")
    return McpImportedTool(
        id=tool_data.id, name=tool_data.name, description=tool_data.description, source=tool_data.source
    )


router.include_router(_oauth_router)

__all__ = ["oauth_callback_router", "router"]
