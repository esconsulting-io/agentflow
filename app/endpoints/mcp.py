"""MCP server registration, credential, discovery, and import endpoints."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator
from sqlalchemy.exc import IntegrityError

from app.endpoints.principal_guards import require_tenant_admin_principal, require_user_principal
from app.endpoints.tool_permissions import require_tool_scope_for_machine
from app.middleware.auth0_middleware import Auth0User, get_current_user
from framework.logging.enhanced_logger import get_logger
from framework.mcp.client import McpClientError
from framework.mcp.credentials import McpCredentialRecord, headers_for_credential
from framework.mcp.models import (
    AuthType,
    CatalogStatus,
    CredentialScope,
    CredentialScopePolicy,
    McpCredentialStatus,
    McpServerRecord,
    McpServerStatus,
    validate_allowed_credential_scopes,
    validate_credential_scope_allowed,
    validate_https_url,
    validate_mcp_display_name,
    validate_mcp_icon,
    validate_mcp_name_segment,
    validate_oauth_scopes_string,
    validate_streamable_http_endpoint,
)
from framework.mcp.service import McpService, McpServiceError
from framework.registry import tool_registry

router = APIRouter(prefix="/mcp", tags=["mcp"])
logger = get_logger()


class McpServerCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str
    display_name: str
    description: str | None = None
    icon: str | None = None
    endpoint_url: str
    allowed_credential_scopes: list[CredentialScope] = Field(default_factory=lambda: ["tenant"])
    default_credential_scope: CredentialScope = "tenant"
    tenant_context_header: str | None = None
    oauth_issuer: str | None = None
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = Field(default=None, repr=False)
    oauth_scopes: str | None = None

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        return validate_mcp_name_segment(value, field_name="name")

    @field_validator("display_name")
    @classmethod
    def validate_display_name(cls, value: str) -> str:
        return validate_mcp_display_name(value, field_name="display_name")

    @field_validator("icon")
    @classmethod
    def validate_icon(cls, value: str | None) -> str | None:
        return validate_mcp_icon(value)

    @field_validator("endpoint_url")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        return validate_streamable_http_endpoint(value)

    @field_validator("allowed_credential_scopes")
    @classmethod
    def validate_scopes(cls, value: list[CredentialScope]) -> list[CredentialScope]:
        return list(validate_allowed_credential_scopes(value))

    @field_validator("oauth_issuer")
    @classmethod
    def validate_oauth_issuer(cls, value: str | None) -> str | None:
        return None if value is None else validate_https_url(value, field_name="oauth_issuer")

    @field_validator("oauth_scopes")
    @classmethod
    def validate_oauth_scopes(cls, value: str | None) -> str | None:
        return None if value is None else validate_oauth_scopes_string(value)


class McpServerUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    display_name: str | None = None
    description: str | None = None
    icon: str | None = None
    endpoint_url: str | None = None
    allowed_credential_scopes: list[CredentialScope] | None = None
    default_credential_scope: CredentialScope | None = None
    tenant_context_header: str | None = None
    oauth_issuer: str | None = None
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = Field(default=None, repr=False)
    oauth_scopes: str | None = None
    status: McpServerStatus | None = None

    @field_validator("display_name")
    @classmethod
    def validate_display_name(cls, value: str | None) -> str | None:
        return None if value is None else validate_mcp_display_name(value, field_name="display_name")

    @field_validator("icon")
    @classmethod
    def validate_icon(cls, value: str | None) -> str | None:
        return validate_mcp_icon(value)

    @field_validator("endpoint_url")
    @classmethod
    def validate_endpoint(cls, value: str | None) -> str | None:
        return None if value is None else validate_streamable_http_endpoint(value)

    @field_validator("allowed_credential_scopes")
    @classmethod
    def validate_scopes(cls, value: list[CredentialScope] | None) -> list[CredentialScope] | None:
        return None if value is None else list(validate_allowed_credential_scopes(value))

    @field_validator("oauth_issuer")
    @classmethod
    def validate_oauth_issuer(cls, value: str | None) -> str | None:
        return None if value is None else validate_https_url(value, field_name="oauth_issuer")

    @field_validator("oauth_scopes")
    @classmethod
    def validate_oauth_scopes(cls, value: str | None) -> str | None:
        return None if value is None else validate_oauth_scopes_string(value)


class McpCredentialSummaryResponse(BaseModel):
    credential_scope: CredentialScope
    user_id: str | None
    auth_type: AuthType
    status: McpCredentialStatus
    background_safe: bool
    refreshable: bool


class McpServerResponse(BaseModel):
    id: str
    name: str
    display_name: str
    description: str | None
    icon: str | None
    endpoint_url: str
    status: McpServerStatus
    allowed_credential_scopes: list[CredentialScope]
    default_credential_scope: CredentialScope
    tenant_context_header: str | None
    oauth_issuer: str | None
    oauth_client_id: str | None
    oauth_scopes: str | None
    has_oauth_client_secret: bool
    catalog_digest: str | None
    last_discovered_at: datetime | None
    catalog_tool_count: int
    imported_tool_count: int
    credentials: list[McpCredentialSummaryResponse] = Field(default_factory=list)


class McpServerDeleteResponse(BaseModel):
    deleted: bool
    id: str
    disabled_imported_tool_count: int


# OAuth credentials are created only via the PR-2 authorization flow, so the public
# write path keeps rejecting auth_type="oauth" at the schema level.
WritableAuthType = Literal["none", "static_headers"]


class McpCredentialUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credential_scope: CredentialScope
    auth_type: WritableAuthType
    payload: dict[str, Any] | None = Field(default=None, repr=False)
    background_safe: StrictBool = False
    refreshable: StrictBool = False


class McpCredentialRotateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    auth_type: WritableAuthType
    payload: dict[str, Any] | None = Field(default=None, repr=False)
    status: Literal["active", "disabled"] = "active"
    background_safe: StrictBool | None = None
    refreshable: StrictBool | None = None


class McpCredentialResponse(BaseModel):
    id: str
    server_id: str
    credential_scope: CredentialScope
    user_id: str | None
    auth_type: AuthType
    status: McpCredentialStatus
    background_safe: bool
    refreshable: bool
    token_expires_at: datetime | None
    created_at: datetime | None
    updated_at: datetime | None


class McpDiscoverRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credential_scope: CredentialScope | None = None


class McpDiscoveredToolResponse(BaseModel):
    remote_tool_name: str
    title: str | None
    description: str | None
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None
    tool_digest: str
    imported_tool_id: str | None = None
    imported_tool_name: str | None = None
    imported_enabled: bool = False
    catalog_status: CatalogStatus | None = None


class McpDiscoveryResponse(BaseModel):
    server_name: str
    server_version: str | None
    protocol_version: str
    catalog_digest: str
    tools: list[McpDiscoveredToolResponse]


class McpToolImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    remote_tool_name: str
    credential_scope_policy: CredentialScopePolicy = "tenant_required"
    catalog_status: Literal["active"] = "active"

    @field_validator("remote_tool_name")
    @classmethod
    def validate_remote_tool_name(cls, value: str) -> str:
        return validate_mcp_name_segment(value, field_name="remote_tool_name")


class McpToolImportResponse(BaseModel):
    tool_id: str
    name: str
    description: str | None
    tool_type: Literal["mcp"]
    require_approval: bool
    assigned: bool


async def _require_mcp_admin(current_user: Auth0User) -> None:
    await require_tenant_admin_principal(current_user, detail="Tenant admin permission required for MCP changes.")
    require_tool_scope_for_machine(current_user, "tools:write")


def _invalidate_tool_registry_after_committed_mcp_mutation(operation: str) -> None:
    try:
        tool_registry.invalidate_tenant_state()
    except Exception as exc:
        logger.error(
            f"Failed to invalidate tool registry tenant state after committed {operation}: {exc}",
            event="mcp.tool_registry_invalidation_failed",
            data={"operation": operation},
            exc_info=True,
        )
        raise HTTPException(
            status_code=500,
            detail="MCP mutation committed but tool registry invalidation failed",
        ) from exc


def _catalog_tool_count(server: McpServerRecord) -> int:
    catalog = server.last_catalog
    if not isinstance(catalog, dict):
        return 0
    tools = catalog.get("tools")
    return len(tools) if isinstance(tools, list) else 0


def _credential_summary_response(credential: McpCredentialRecord) -> McpCredentialSummaryResponse:
    return McpCredentialSummaryResponse(
        credential_scope=credential.credential_scope,
        user_id=credential.user_id,
        auth_type=credential.auth_type,
        status=credential.status,
        background_safe=credential.background_safe,
        refreshable=credential.refreshable,
    )


def _credential_response(credential: McpCredentialRecord) -> McpCredentialResponse:
    return McpCredentialResponse(
        id=credential.id,
        server_id=credential.server_id,
        credential_scope=credential.credential_scope,
        user_id=credential.user_id,
        auth_type=credential.auth_type,
        status=credential.status,
        background_safe=credential.background_safe,
        refreshable=credential.refreshable,
        token_expires_at=credential.token_expires_at,
        created_at=credential.created_at,
        updated_at=credential.updated_at,
    )


async def _credential_summaries(server_id: str, current_user: Auth0User) -> list[McpCredentialSummaryResponse]:
    user_id = current_user.auth0_user_id if current_user.auth0_user_id else None
    credentials = await McpService.list_credentials(server_id=server_id, user_id=user_id)
    return [_credential_summary_response(credential) for credential in credentials]


def _server_response(
    server: McpServerRecord,
    *,
    imported_tool_count: int = 0,
    credentials: list[McpCredentialSummaryResponse],
) -> McpServerResponse:
    return McpServerResponse(
        id=server.id,
        name=server.name,
        display_name=server.display_name,
        description=server.description,
        icon=server.icon,
        endpoint_url=server.endpoint_url,
        status=server.status,
        allowed_credential_scopes=list(server.allowed_credential_scopes),
        default_credential_scope=server.default_credential_scope,
        tenant_context_header=server.tenant_context_header,
        oauth_issuer=server.oauth_issuer,
        oauth_client_id=server.oauth_client_id,
        oauth_scopes=server.oauth_scopes,
        has_oauth_client_secret=server.has_oauth_client_secret,
        catalog_digest=server.catalog_digest,
        last_discovered_at=server.last_discovered_at,
        catalog_tool_count=_catalog_tool_count(server),
        imported_tool_count=imported_tool_count,
        credentials=credentials,
    )


async def _server_response_with_lookups(server: McpServerRecord, current_user: Auth0User) -> McpServerResponse:
    imported_tools, credentials = await asyncio.gather(
        McpService.list_imported_tools(server.id),
        _credential_summaries(server.id, current_user),
    )
    return _server_response(
        server,
        imported_tool_count=len(imported_tools),
        credentials=credentials,
    )


async def _discovery_response(discovery, *, server_id: str) -> McpDiscoveryResponse:
    imported_tools = await McpService.list_imported_tools(server_id)
    imported_by_remote_name: dict[str, Any] = {}
    for tool_data in imported_tools:
        mcp_config = (tool_data.configuration or {}).get("mcp")
        if isinstance(mcp_config, dict) and isinstance(mcp_config.get("remote_tool_name"), str):
            imported_by_remote_name[mcp_config["remote_tool_name"]] = (tool_data, mcp_config)
    tool_responses: list[McpDiscoveredToolResponse] = []
    for tool in discovery.tools:
        imported = imported_by_remote_name.get(tool.remote_tool_name)
        imported_tool = imported[0] if imported else None
        imported_config = imported[1] if imported else None
        tool_responses.append(
            McpDiscoveredToolResponse(
                remote_tool_name=tool.remote_tool_name,
                title=tool.title,
                description=tool.description,
                input_schema=tool.input_schema,
                output_schema=tool.output_schema,
                tool_digest=tool.digest,
                imported_tool_id=imported_tool.id if imported_tool else None,
                imported_tool_name=imported_tool.name if imported_tool else None,
                imported_enabled=bool(imported_tool.is_active) if imported_tool else False,
                catalog_status=imported_config.get("catalog_status") if imported_config else None,
            )
        )
    return McpDiscoveryResponse(
        server_name=discovery.server_name,
        server_version=discovery.server_version,
        protocol_version=discovery.protocol_version,
        catalog_digest=discovery.catalog_digest,
        tools=tool_responses,
    )


@router.post("/servers", response_model=McpServerResponse, status_code=status.HTTP_201_CREATED)
async def create_mcp_server(
    request: McpServerCreateRequest,
    current_user: Auth0User = Depends(get_current_user),
) -> McpServerResponse:
    await _require_mcp_admin(current_user)
    try:
        server = await McpService.create_server(
            name=request.name,
            display_name=request.display_name,
            description=request.description,
            icon=request.icon,
            endpoint_url=request.endpoint_url,
            allowed_credential_scopes=request.allowed_credential_scopes,
            default_credential_scope=request.default_credential_scope,
            tenant_context_header=request.tenant_context_header,
            oauth_issuer=request.oauth_issuer,
            oauth_client_id=request.oauth_client_id,
            oauth_client_secret=request.oauth_client_secret,
            oauth_scopes=request.oauth_scopes,
        )
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"MCP server named '{request.name}' already exists") from exc
    except McpServiceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _server_response(server, credentials=await _credential_summaries(server.id, current_user))


@router.get("/servers", response_model=list[McpServerResponse])
async def list_mcp_servers(current_user: Auth0User = Depends(get_current_user)) -> list[McpServerResponse]:
    await _require_mcp_admin(current_user)
    servers = await McpService.list_servers()
    return list(await asyncio.gather(*(_server_response_with_lookups(server, current_user) for server in servers)))


@router.get("/servers/{server_id}", response_model=McpServerResponse)
async def get_mcp_server(
    server_id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
) -> McpServerResponse:
    await _require_mcp_admin(current_user)
    try:
        server = await McpService.get_server(server_id)
        if server is None:
            raise HTTPException(status_code=404, detail=f"MCP server '{server_id}' not found")
    except HTTPException:
        raise
    except (McpServiceError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return await _server_response_with_lookups(server, current_user)


@router.patch("/servers/{server_id}", response_model=McpServerResponse)
async def update_mcp_server(
    request: McpServerUpdateRequest,
    server_id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
) -> McpServerResponse:
    await _require_mcp_admin(current_user)
    update_payload = {field: getattr(request, field) for field in request.model_fields_set}
    try:
        server = await McpService.update_server(server_id, **update_payload)
        if server is None:
            raise HTTPException(status_code=404, detail=f"MCP server '{server_id}' not found")
    except HTTPException:
        raise
    except McpServiceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _invalidate_tool_registry_after_committed_mcp_mutation("mcp server update")
    imported_tool_count = len(await McpService.list_imported_tools(server.id))
    return _server_response(
        server,
        imported_tool_count=imported_tool_count,
        credentials=await _credential_summaries(server.id, current_user),
    )


@router.delete("/servers/{server_id}", response_model=McpServerDeleteResponse)
async def delete_mcp_server(
    server_id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
) -> McpServerDeleteResponse:
    await _require_mcp_admin(current_user)
    try:
        disabled_tool_count = await McpService.delete_server(server_id)
        if disabled_tool_count is None:
            raise HTTPException(status_code=404, detail=f"MCP server '{server_id}' not found")
    except HTTPException:
        raise
    except McpServiceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _invalidate_tool_registry_after_committed_mcp_mutation("mcp server delete")
    return McpServerDeleteResponse(deleted=True, id=server_id, disabled_imported_tool_count=disabled_tool_count)


@router.post("/servers/{server_id}/credentials", response_model=McpCredentialResponse)
async def upsert_mcp_credential(
    request: McpCredentialUpsertRequest,
    server_id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
) -> McpCredentialResponse:
    if request.credential_scope == "tenant":
        await _require_mcp_admin(current_user)
        user_id = None
    else:
        require_user_principal(current_user, detail="User MCP credentials require a user principal.")
        user_id = current_user.auth0_user_id
    try:
        credential = await McpService.upsert_credential(
            server_id=server_id,
            credential_scope=request.credential_scope,
            user_id=user_id,
            auth_type=request.auth_type,
            payload=request.payload,
            background_safe=request.background_safe,
            refreshable=request.refreshable,
        )
    except McpServiceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _credential_response(credential)


@router.get("/servers/{server_id}/credentials", response_model=list[McpCredentialResponse])
async def list_mcp_credentials(
    server_id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
) -> list[McpCredentialResponse]:
    await _require_mcp_admin(current_user)
    try:
        credentials = await McpService.list_credentials(
            server_id=server_id,
            user_id=None,
            include_all_user_credentials=True,
        )
    except (McpServiceError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return [_credential_response(credential) for credential in credentials]


async def _load_credential_for_mutation(
    *,
    server_id: str,
    credential_id: str,
    current_user: Auth0User,
) -> McpCredentialRecord:
    try:
        await _require_mcp_admin(current_user)
        credential = await McpService.get_credential(
            server_id=server_id,
            credential_id=credential_id,
            user_id=None,
            include_all_user_credentials=True,
        )
    except HTTPException as exc:
        if exc.status_code != status.HTTP_403_FORBIDDEN:
            raise
        require_user_principal(current_user, detail="User MCP credential changes require a user principal.")
        credential = await McpService.get_credential(
            server_id=server_id,
            credential_id=credential_id,
            user_id=current_user.auth0_user_id,
        )
        if credential is not None and (
            credential.credential_scope != "user" or credential.user_id != current_user.auth0_user_id
        ):
            raise HTTPException(status_code=403, detail="Only tenant admins can mutate tenant MCP credentials") from exc
    except (McpServiceError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if credential is None:
        raise HTTPException(status_code=404, detail=f"MCP credential '{credential_id}' not found")
    return credential


@router.put("/servers/{server_id}/credentials/{credential_id}", response_model=McpCredentialResponse)
async def rotate_mcp_credential(
    request: McpCredentialRotateRequest,
    server_id: str = Path(...),
    credential_id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
) -> McpCredentialResponse:
    credential = await _load_credential_for_mutation(
        server_id=server_id,
        credential_id=credential_id,
        current_user=current_user,
    )
    try:
        updated = await McpService.update_credential(
            server_id=server_id,
            credential_id=credential.id,
            auth_type=request.auth_type,
            payload=request.payload,
            status=request.status,
            background_safe=request.background_safe,
            refreshable=request.refreshable,
        )
        if updated is None:
            raise HTTPException(status_code=404, detail=f"MCP credential '{credential_id}' not found")
    except HTTPException:
        raise
    except (McpServiceError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return _credential_response(updated)


@router.delete("/servers/{server_id}/credentials/{credential_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_mcp_credential(
    server_id: str = Path(...),
    credential_id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
) -> None:
    credential = await _load_credential_for_mutation(
        server_id=server_id,
        credential_id=credential_id,
        current_user=current_user,
    )
    try:
        deleted = await McpService.delete_credential(server_id=server_id, credential_id=credential.id)
    except (McpServiceError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if not deleted:
        raise HTTPException(status_code=404, detail=f"MCP credential '{credential_id}' not found")
    return None


@router.post("/servers/{server_id}/discover", response_model=McpDiscoveryResponse)
async def discover_mcp_server(
    request: McpDiscoverRequest,
    server_id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
) -> McpDiscoveryResponse:
    await _require_mcp_admin(current_user)
    return await _discover_mcp_server(request=request, server_id=server_id, current_user=current_user)


@router.post("/servers/{server_id}/test", response_model=McpDiscoveryResponse)
async def test_mcp_server_connection(
    request: McpDiscoverRequest,
    server_id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
) -> McpDiscoveryResponse:
    return await _discover_mcp_server(request=request, server_id=server_id, current_user=current_user)


async def _discover_mcp_server(
    *,
    request: McpDiscoverRequest,
    server_id: str,
    current_user: Auth0User,
) -> McpDiscoveryResponse:
    await _require_mcp_admin(current_user)
    try:
        server = await McpService.get_server(server_id)
        if server is None:
            raise HTTPException(status_code=404, detail=f"MCP server '{server_id}' not found")
        credential_scope = (
            request.credential_scope if request.credential_scope is not None else server.default_credential_scope
        )
        validate_credential_scope_allowed(
            credential_scope=credential_scope,
            allowed_credential_scopes=server.allowed_credential_scopes,
        )
        if credential_scope == "user":
            require_user_principal(current_user, detail="User MCP discovery requires a user principal.")
        user_id = current_user.auth0_user_id if credential_scope == "user" else None
        credential = await McpService.get_runtime_credential(
            server_id=server.id,
            credential_scope=credential_scope,
            user_id=user_id,
        )
        if credential is None:
            raise McpServiceError(f"MCP {credential_scope} credential is not configured for server '{server.name}'")
        headers = headers_for_credential(
            credential,
            credential_scope=credential_scope,
            supports_async=False,
            tenant_id=current_user.tenant_name,
            tenant_context_header=server.tenant_context_header,
        )
        discovery = await McpService.discover_server(server.id, headers=headers)
    except HTTPException:
        raise
    except McpClientError as exc:
        # Remote discovery fails before update_server_catalog mutates tenant MCP catalog state.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except McpServiceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _invalidate_tool_registry_after_committed_mcp_mutation("mcp discovery")
    return await _discovery_response(discovery, server_id=server.id)


@router.post("/servers/{server_id}/tools/import", response_model=McpToolImportResponse)
async def import_mcp_tool(
    request: McpToolImportRequest,
    server_id: str = Path(...),
    current_user: Auth0User = Depends(get_current_user),
) -> McpToolImportResponse:
    await _require_mcp_admin(current_user)
    try:
        tool_data = await McpService.import_tool(
            server_id=server_id,
            remote_tool_name=request.remote_tool_name,
            created_by_user_id=current_user.auth0_user_id,
            credential_scope_policy=request.credential_scope_policy,
            catalog_status=request.catalog_status,
        )
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"MCP tool '{request.remote_tool_name}' already imported") from exc
    except (McpServiceError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _invalidate_tool_registry_after_committed_mcp_mutation("mcp tool import")
    return McpToolImportResponse(
        tool_id=tool_data.id,
        name=tool_data.name,
        description=tool_data.description,
        tool_type=tool_data.tool_type,
        require_approval=True,
        assigned=False,
    )
