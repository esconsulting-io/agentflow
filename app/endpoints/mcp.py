"""MCP server registration, credential, discovery, and import endpoints."""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, status
from pydantic import BaseModel, ConfigDict, Field, StrictBool, field_validator
from sqlalchemy.exc import IntegrityError

from app.endpoints.principal_guards import require_tenant_admin_principal, require_user_principal
from app.endpoints.shared import get_agent_registry
from app.endpoints.tool_permissions import require_tool_scope_for_machine
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from config.settings import MAIN_AGENT_NAME, settings
from framework.logging.enhanced_logger import get_logger
from framework.mcp.catalog import (
    McpCatalogManifest,
    McpCatalogNextAction,
    McpCatalogRiskTier,
    McpCatalogStatus,
    McpCatalogTransport,
    get_mcp_catalog_manifest,
    list_mcp_catalog_manifests,
)
from framework.mcp.client import DiscoveredMcpTool, McpClientError, McpDiscoveryResult
from framework.mcp.credentials import McpCredentialRecord, McpCredentialSummaryRecord, headers_for_credential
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
from framework.mcp.oauth_flow import (
    McpOauthFlowError,
    complete_authorization,
    peek_oauth_state,
    start_authorization,
    validate_redirect_uri,
)
from framework.mcp.service import McpService, McpServiceError
from framework.mcp.token_refresh import (
    McpReauthRequiredError,
    McpTokenRefreshError,
    oauth_token_needs_refresh,
    refresh_oauth_credential,
)
from framework.registry import tool_registry
from framework.security.redaction import redact_text

router = APIRouter(prefix="/mcp", tags=["mcp"])
logger = get_logger()
MCP_CATALOG_ID_PATH = Path(min_length=2, max_length=64, pattern=r"^[a-z][a-z0-9_]{1,63}$")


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
    needs_reauth: bool
    background_safe: bool
    refreshable: bool
    token_expires_at: datetime | None
    created_at: datetime | None
    updated_at: datetime | None


class McpOauthStartRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credential_scope: CredentialScope | None = None
    redirect_uri: str


class McpOauthStartResponse(BaseModel):
    authorization_url: str
    state: str
    expires_at: datetime


class McpOauthExchangeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(repr=False)
    state: str
    redirect_uri: str
    background_safe: StrictBool | None = None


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
    source: Literal["mcp_server"]
    require_approval: bool
    assigned: bool


class McpCatalogItemResponse(BaseModel):
    catalog_id: str
    display_name: str
    category: str
    description: str
    status: McpCatalogStatus
    status_reason: str
    source_urls: list[str]
    transport: McpCatalogTransport
    auth_type: AuthType | None
    endpoint_url: str | None
    server_name: str | None
    icon: str | None
    allowed_credential_scopes: list[CredentialScope]
    default_credential_scope: CredentialScope
    next_action: McpCatalogNextAction
    installable: bool
    risk_tier: McpCatalogRiskTier
    read_write_notes: str
    supports_secretless_discovery: bool
    supports_secretless_oauth_metadata: bool
    validation_notes: str


class McpCatalogListResponse(BaseModel):
    items: list[McpCatalogItemResponse]


class McpCatalogInstallRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    default_credential_scope: CredentialScope | None = None


class McpCatalogInstallResponse(BaseModel):
    catalog: McpCatalogItemResponse
    next_action: McpCatalogNextAction
    message: str
    server: McpServerResponse | None = None
    provisioned_tool_names: list[str] = Field(default_factory=list)


async def _require_mcp_admin(current_user: AuthenticatedPrincipal) -> None:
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


async def _invalidate_mcp_provisioning_caches(server_id: str) -> None:
    tool_registry.invalidate_tenant_state()
    try:
        await get_agent_registry().invalidate_cache()
    except Exception as exc:  # noqa: BLE001 - cache refresh is best-effort, never fatal
        logger.warning(
            f"Auto-provision could not invalidate the agent cache: {redact_text(str(exc))}",
            event="mcp.auto_provision_agent_cache_invalidation_failed",
            data={"server_id": server_id},
        )


async def _provision_mcp_discovery_to_main_agent(
    *,
    server: McpServerRecord,
    discovery: McpDiscoveryResult,
    credential_scope: CredentialScope,
    actor_user_id: str,
) -> list[str]:
    credential_scope_policy = "tenant_required" if credential_scope == "tenant" else "user_required"
    provisioned = await McpService.provision_catalog_tools_to_agent(
        server=server,
        discovery=discovery,
        created_by_user_id=actor_user_id,
        credential_scope_policy=credential_scope_policy,
        agent_name=MAIN_AGENT_NAME,
    )
    if provisioned:
        await _invalidate_mcp_provisioning_caches(server.id)
        logger.info(
            f"Auto-provisioned {len(provisioned)} MCP tool(s) from server {server.name!r} to {MAIN_AGENT_NAME}",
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
        or not isinstance(server_name, str)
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
            )
        )
    return McpDiscoveryResult(
        server_name=server_name,
        server_version=server_version,
        protocol_version=protocol_version,
        tools=tools,
        catalog_digest=catalog_digest,
    )


async def _auto_provision_existing_mcp_catalog_after_server_save(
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
    if server.status != "active":
        return []
    discovery = _stored_catalog_discovery(server)
    if discovery is None:
        return []
    credential_scope = server.default_credential_scope
    user_id = current_user.user_id if credential_scope == "user" else None
    try:
        credential = await McpService.get_runtime_credential(
            server_id=server.id,
            credential_scope=credential_scope,
            user_id=user_id,
        )
        if credential is None or credential.status != "active":
            return []
        return await _provision_mcp_discovery_to_main_agent(
            server=server,
            discovery=discovery,
            credential_scope=credential_scope,
            actor_user_id=current_user.user_id,
        )
    except Exception as exc:  # noqa: BLE001 - the server save already committed
        logger.warning(
            f"Best-effort MCP auto-provision after server save failed: {redact_text(str(exc))}",
            event="mcp.auto_provision_after_server_save_failed",
            data={"server_id": server.id, "credential_scope": credential_scope},
        )
        return []


async def _auto_provision_mcp_after_credential_change(
    *,
    server_id: str,
    credential: McpCredentialRecord,
    tenant_id: str | None,
    actor_user_id: str,
) -> None:
    """Discover the catalog and provision its tools to MainAgent the moment a credential
    becomes usable, so a connected MCP server's tools are immediately callable without a
    manual import/enable/assign pass.

    Post-commit best-effort: the credential write already committed, so every failure here
    is swallowed and logged rather than turned into a 5xx. ``CancelledError`` (a
    ``BaseException``) still propagates so request cancellation is honored. A 401 flips an
    oauth credential to ``needs_reauth`` to mirror the manual discovery path. Only brand-new
    catalog tools are provisioned, so admin enable/assign overrides on already-imported
    tools survive a reconnect.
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
        discovery = await McpService.discover_server(server.id, headers=headers)
        await _provision_mcp_discovery_to_main_agent(
            server=server,
            discovery=discovery,
            credential_scope=credential.credential_scope,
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
        )


async def _flag_credential_needs_reauth_best_effort(
    *,
    server_id: str,
    credential: McpCredentialRecord,
) -> None:
    try:
        await McpService.set_credential_needs_reauth(server_id=server_id, credential_id=credential.id)
    except Exception as exc:  # noqa: BLE001 - reauth flagging is itself best-effort
        logger.warning(
            f"Failed to flag MCP credential needs_reauth during best-effort provisioning: {redact_text(str(exc))}",
            event="mcp.auto_provision_reauth_flag_failed",
            data={
                "server_id": server_id,
                "credential_id": credential.id,
                "credential_scope": credential.credential_scope,
            },
        )


def _catalog_tool_count(server: McpServerRecord) -> int:
    catalog = server.last_catalog
    if not isinstance(catalog, dict):
        return 0
    tools = catalog.get("tools")
    return len(tools) if isinstance(tools, list) else 0


def _catalog_response(manifest: McpCatalogManifest) -> McpCatalogItemResponse:
    return McpCatalogItemResponse(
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
        allowed_credential_scopes=list(manifest.allowed_credential_scopes),
        default_credential_scope=manifest.default_credential_scope,
        next_action=manifest.next_action,
        installable=manifest.installable,
        risk_tier=manifest.risk_tier,
        read_write_notes=manifest.read_write_notes,
        supports_secretless_discovery=manifest.supports_secretless_discovery,
        supports_secretless_oauth_metadata=manifest.supports_secretless_oauth_metadata,
        validation_notes=manifest.validation_notes,
    )


def _catalog_manifest_visible(manifest: McpCatalogManifest) -> bool:
    return manifest.installable


def _get_visible_mcp_catalog_manifest(catalog_id: str) -> McpCatalogManifest | None:
    manifest = get_mcp_catalog_manifest(catalog_id)
    if manifest is None or not _catalog_manifest_visible(manifest):
        return None
    return manifest


def _credential_summary_response(
    credential: McpCredentialRecord | McpCredentialSummaryRecord,
) -> McpCredentialSummaryResponse:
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
        needs_reauth=credential.status == "needs_reauth",
        background_safe=credential.background_safe,
        refreshable=credential.refreshable,
        token_expires_at=credential.token_expires_at,
        created_at=credential.created_at,
        updated_at=credential.updated_at,
    )


async def _credential_summaries(
    server_id: str, current_user: AuthenticatedPrincipal
) -> list[McpCredentialSummaryResponse]:
    user_id = current_user.user_id if current_user.user_id else None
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


async def _find_mcp_server_by_name(name: str) -> McpServerRecord | None:
    servers = await McpService.list_servers()
    for server in servers:
        if server.name == name:
            return server
    return None


async def _server_response_with_lookups(
    server: McpServerRecord, current_user: AuthenticatedPrincipal
) -> McpServerResponse:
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


@router.get("/catalog", response_model=McpCatalogListResponse)
async def list_mcp_catalog(
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> McpCatalogListResponse:
    await _require_mcp_admin(current_user)
    return McpCatalogListResponse(
        items=[
            _catalog_response(manifest)
            for manifest in list_mcp_catalog_manifests()
            if _catalog_manifest_visible(manifest)
        ]
    )


@router.get("/catalog/{catalog_id}", response_model=McpCatalogItemResponse)
async def get_mcp_catalog_item(
    catalog_id: Annotated[str, MCP_CATALOG_ID_PATH],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> McpCatalogItemResponse:
    await _require_mcp_admin(current_user)
    manifest = _get_visible_mcp_catalog_manifest(catalog_id)
    if manifest is None:
        raise HTTPException(status_code=404, detail=f"MCP catalog item '{catalog_id}' not found")
    return _catalog_response(manifest)


@router.post("/catalog/{catalog_id}/install", response_model=McpCatalogInstallResponse)
async def install_mcp_catalog_item(
    request: McpCatalogInstallRequest,
    catalog_id: Annotated[str, MCP_CATALOG_ID_PATH],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> McpCatalogInstallResponse:
    await _require_mcp_admin(current_user)
    manifest = _get_visible_mcp_catalog_manifest(catalog_id)
    if manifest is None:
        raise HTTPException(status_code=404, detail=f"MCP catalog item '{catalog_id}' not found")
    catalog = _catalog_response(manifest)
    if manifest.endpoint_url is None or manifest.server_name is None or manifest.auth_type is None:
        raise HTTPException(status_code=500, detail=f"MCP catalog item '{catalog_id}' is missing install metadata")
    default_scope = request.default_credential_scope or manifest.default_credential_scope
    try:
        validate_credential_scope_allowed(
            credential_scope=default_scope,
            allowed_credential_scopes=manifest.allowed_credential_scopes,
            field_name="default_credential_scope",
        )
        existing = await _find_mcp_server_by_name(manifest.server_name)
        if existing is None:
            server = await McpService.create_server(
                name=manifest.server_name,
                display_name=manifest.display_name,
                description=manifest.description,
                icon=manifest.icon,
                endpoint_url=manifest.endpoint_url,
                allowed_credential_scopes=manifest.allowed_credential_scopes,
                default_credential_scope=default_scope,
                tenant_context_header=manifest.tenant_context_header,
            )
        else:
            server = await McpService.update_server(
                existing.id,
                display_name=manifest.display_name,
                description=manifest.description,
                icon=manifest.icon,
                endpoint_url=manifest.endpoint_url,
                allowed_credential_scopes=manifest.allowed_credential_scopes,
                default_credential_scope=default_scope,
                tenant_context_header=manifest.tenant_context_header,
                status="active",
            )
            if server is None:
                raise HTTPException(status_code=404, detail=f"MCP server '{existing.id}' not found")
    except HTTPException:
        raise
    except IntegrityError as exc:
        raise HTTPException(
            status_code=409, detail=f"MCP server named '{manifest.server_name}' already exists"
        ) from exc
    except (McpServiceError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc

    provisioned = await _auto_provision_existing_mcp_catalog_after_server_save(
        server=server,
        current_user=current_user,
    )
    if not provisioned:
        _invalidate_tool_registry_after_committed_mcp_mutation("mcp catalog install")
    server_response = _server_response(
        server,
        imported_tool_count=len(await McpService.list_imported_tools(server.id)),
        credentials=await _credential_summaries(server.id, current_user),
    )
    return McpCatalogInstallResponse(
        catalog=catalog,
        next_action=manifest.next_action,
        message=f"MCP server '{manifest.display_name}' is installed. Next action: {manifest.next_action}.",
        server=server_response,
        provisioned_tool_names=provisioned,
    )


@router.post("/servers", response_model=McpServerResponse, status_code=status.HTTP_201_CREATED)
async def create_mcp_server(
    request: McpServerCreateRequest,
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> McpServerResponse:
    await _require_mcp_admin(current_user)
    try:
        server = await McpService.create_server(
            name=request.name,
            display_name=request.display_name,
            description=request.description,
            icon=request.icon,
            endpoint_url=request.endpoint_url,
            allowed_credential_scopes=tuple(request.allowed_credential_scopes),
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
async def list_mcp_servers(current_user: AuthenticatedPrincipal = Depends(get_current_user)) -> list[McpServerResponse]:
    await _require_mcp_admin(current_user)
    servers = await McpService.list_servers()
    server_ids = [server.id for server in servers]
    imported_tool_counts, credential_summaries = await asyncio.gather(
        McpService.count_imported_tools_by_server(server_ids),
        McpService.list_visible_credential_summaries_by_server(
            server_ids=server_ids,
            user_id=current_user.user_id if current_user.user_id else None,
        ),
    )
    return [
        _server_response(
            server,
            imported_tool_count=imported_tool_counts[server.id],
            credentials=[_credential_summary_response(summary) for summary in credential_summaries[server.id]],
        )
        for server in servers
    ]


@router.get("/servers/{server_id}", response_model=McpServerResponse)
async def get_mcp_server(
    server_id: str = Path(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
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
    provisioned = await _auto_provision_existing_mcp_catalog_after_server_save(
        server=server,
        current_user=current_user,
    )
    if not provisioned:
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> McpCredentialResponse:
    if request.credential_scope == "tenant":
        await _require_mcp_admin(current_user)
        user_id = None
    else:
        require_user_principal(current_user, detail="User MCP credentials require a user principal.")
        user_id = current_user.user_id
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
    await _auto_provision_mcp_after_credential_change(
        server_id=server_id,
        credential=credential,
        tenant_id=current_user.tenant_name,
        actor_user_id=current_user.user_id,
    )
    return _credential_response(credential)


@router.get("/servers/{server_id}/credentials", response_model=list[McpCredentialResponse])
async def list_mcp_credentials(
    server_id: str = Path(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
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


@router.get("/servers/{server_id}/credentials/self", response_model=list[McpCredentialResponse])
async def list_self_mcp_credentials(
    server_id: str = Path(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> list[McpCredentialResponse]:
    """Return the caller's own user-scoped credential metadata (0 or 1 items).

    No admin requirement: this lets the owning user see and (via the existing
    rotate/delete routes) revoke their own grant.
    """
    require_user_principal(current_user, detail="User MCP credentials require a user principal.")
    user_id = current_user.user_id
    try:
        credentials = await McpService.list_credentials(server_id=server_id, user_id=user_id)
    except (McpServiceError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    own = [
        credential
        for credential in credentials
        if credential.credential_scope == "user" and credential.user_id == user_id
    ]
    return [_credential_response(credential) for credential in own]


async def _resolve_oauth_scope_and_user(
    *,
    server: McpServerRecord,
    requested_scope: CredentialScope | None,
    current_user: AuthenticatedPrincipal,
) -> tuple[CredentialScope, str | None]:
    """Resolve + authorize the credential scope for an MCP OAuth flow.

    Mirrors the credential POST authz split: tenant scope requires MCP admin;
    user scope requires a user principal bound to the caller's auth0 user id.
    """
    credential_scope = requested_scope if requested_scope is not None else server.default_credential_scope
    try:
        validate_credential_scope_allowed(
            credential_scope=credential_scope,
            allowed_credential_scopes=server.allowed_credential_scopes,
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    if credential_scope == "tenant":
        await _require_mcp_admin(current_user)
        return credential_scope, None
    require_user_principal(current_user, detail="User MCP OAuth flows require a user principal.")
    return credential_scope, current_user.user_id


@router.post("/servers/{server_id}/oauth/start", response_model=McpOauthStartResponse)
async def start_mcp_oauth(
    request: McpOauthStartRequest,
    server_id: str = Path(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> McpOauthStartResponse:
    server = await McpService.get_server(server_id)
    if server is None:
        raise HTTPException(status_code=404, detail=f"MCP server '{server_id}' not found")
    credential_scope, user_id = await _resolve_oauth_scope_and_user(
        server=server,
        requested_scope=request.credential_scope,
        current_user=current_user,
    )
    try:
        redirect_uri = validate_redirect_uri(
            request.redirect_uri,
            allowed_origins_raw=settings.MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS,
        )
        result = await start_authorization(
            server=server,
            credential_scope=credential_scope,
            user_id=user_id,
            redirect_uri=redirect_uri,
        )
    except McpOauthFlowError as exc:
        raise HTTPException(status_code=422, detail=redact_text(str(exc))) from exc
    except McpServiceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return McpOauthStartResponse(
        authorization_url=result.authorization_url,
        state=result.state,
        expires_at=result.expires_at,
    )


@router.post("/servers/{server_id}/oauth/exchange", response_model=McpCredentialResponse)
async def exchange_mcp_oauth(
    request: McpOauthExchangeRequest,
    server_id: str = Path(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> McpCredentialResponse:
    server = await McpService.get_server(server_id)
    if server is None:
        raise HTTPException(status_code=404, detail=f"MCP server '{server_id}' not found")
    # Read the binding the flow was *started* with (scope, initiator, redirect)
    # so the scope-appropriate authz gate + same-initiator check run before the
    # consume-once exchange. A generic invalid-state error is returned when the
    # state is unknown/consumed/expired to avoid leaking which condition failed.
    binding = await peek_oauth_state(state=request.state)
    if binding is None or binding.server_id != server.id:
        raise HTTPException(status_code=422, detail="Invalid or expired MCP OAuth state")
    if binding.credential_scope == "tenant":
        await _require_mcp_admin(current_user)
        user_id = None
    else:
        require_user_principal(current_user, detail="User MCP OAuth flows require a user principal.")
        user_id = current_user.user_id
        if binding.user_id != user_id:
            raise HTTPException(status_code=403, detail="Only the initiating user can complete this MCP OAuth flow")
    background_safe = bool(request.background_safe) if request.background_safe is not None else False
    try:
        result = await complete_authorization(
            server=server,
            credential_scope=binding.credential_scope,
            user_id=user_id,
            code=request.code,
            state=request.state,
            redirect_uri=request.redirect_uri,
            background_safe=background_safe,
        )
    except McpOauthFlowError as exc:
        raise HTTPException(status_code=422, detail=redact_text(str(exc))) from exc
    except McpServiceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _invalidate_tool_registry_after_committed_mcp_mutation("mcp oauth exchange")
    await _auto_provision_mcp_after_credential_change(
        server_id=server.id,
        credential=result.credential,
        tenant_id=current_user.tenant_name,
        actor_user_id=current_user.user_id,
    )
    return _credential_response(result.credential)


async def _load_credential_for_mutation(
    *,
    server_id: str,
    credential_id: str,
    current_user: AuthenticatedPrincipal,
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
            user_id=current_user.user_id,
        )
        if credential is not None and (
            credential.credential_scope != "user" or credential.user_id != current_user.user_id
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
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
    await _auto_provision_mcp_after_credential_change(
        server_id=server_id,
        credential=updated,
        tenant_id=current_user.tenant_name,
        actor_user_id=current_user.user_id,
    )
    return _credential_response(updated)


@router.delete("/servers/{server_id}/credentials/{credential_id}", status_code=status.HTTP_204_NO_CONTENT)
async def delete_mcp_credential(
    server_id: str = Path(...),
    credential_id: str = Path(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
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
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> McpDiscoveryResponse:
    await _require_mcp_admin(current_user)
    return await _discover_mcp_server(request=request, server_id=server_id, current_user=current_user)


@router.post("/servers/{server_id}/test", response_model=McpDiscoveryResponse)
async def test_mcp_server_connection(
    request: McpDiscoverRequest,
    server_id: str = Path(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> McpDiscoveryResponse:
    return await _discover_mcp_server(request=request, server_id=server_id, current_user=current_user)


async def _discover_mcp_server(
    *,
    request: McpDiscoverRequest,
    server_id: str,
    current_user: AuthenticatedPrincipal,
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
        user_id = current_user.user_id if credential_scope == "user" else None
        credential = await McpService.get_runtime_credential(
            server_id=server.id,
            credential_scope=credential_scope,
            user_id=user_id,
        )
        if credential is None:
            raise McpServiceError(f"MCP {credential_scope} credential is not configured for server '{server.name}'")
        # A grant already flipped to needs_reauth must surface the structured
        # reauth signal regardless of token expiry, not a generic
        # credential-inactive error.
        if credential.auth_type == "oauth" and credential.status == "needs_reauth":
            raise McpReauthRequiredError(
                server_id=server.id,
                server_name=server.name,
                credential_scope=credential_scope,
            )
        # Proactively refresh an expiring oauth credential before connecting, the
        # same locked refresh the runtime path uses.
        if credential.auth_type == "oauth" and credential.refreshable and oauth_token_needs_refresh(credential):
            credential = await refresh_oauth_credential(
                server=server,
                credential=credential,
                reason="discover_pre_call",
            )
        headers = headers_for_credential(
            credential,
            credential_scope=credential_scope,
            supports_async=False,
            tenant_id=current_user.tenant_name,
            tenant_context_header=server.tenant_context_header,
        )
        try:
            discovery = await McpService.discover_server(server.id, headers=headers)
        except McpClientError as exc:
            # A 401 with an oauth credential means a dead token: flip it to
            # needs_reauth and surface the structured reauth signal (409). A 403
            # is a permission decision, not a dead token, so it falls through to
            # the generic redacted 422 below.
            if credential.auth_type == "oauth" and exc.status_code == 401:
                await McpService.set_credential_needs_reauth(
                    server_id=server.id,
                    credential_id=credential.id,
                )
                raise McpReauthRequiredError(
                    server_id=server.id,
                    server_name=server.name,
                    credential_scope=credential_scope,
                ) from exc
            raise
    except HTTPException:
        raise
    except McpTokenRefreshError as exc:
        raise HTTPException(status_code=422, detail=redact_text(str(exc))) from exc
    except McpClientError as exc:
        # Remote discovery fails before update_server_catalog mutates tenant MCP catalog state.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except McpServiceError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    provisioned = await _provision_mcp_discovery_to_main_agent(
        server=server,
        discovery=discovery,
        credential_scope=credential_scope,
        actor_user_id=current_user.user_id,
    )
    if not provisioned:
        _invalidate_tool_registry_after_committed_mcp_mutation("mcp discovery")
    return await _discovery_response(discovery, server_id=server.id)


@router.post("/servers/{server_id}/tools/import", response_model=McpToolImportResponse)
async def import_mcp_tool(
    request: McpToolImportRequest,
    server_id: str = Path(...),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> McpToolImportResponse:
    await _require_mcp_admin(current_user)
    try:
        tool_data = await McpService.import_tool(
            server_id=server_id,
            remote_tool_name=request.remote_tool_name,
            created_by_user_id=current_user.user_id,
            credential_scope_policy=request.credential_scope_policy,
            catalog_status=request.catalog_status,
        )
    except IntegrityError as exc:
        raise HTTPException(status_code=409, detail=f"MCP tool '{request.remote_tool_name}' already imported") from exc
    except (McpServiceError, TypeError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    _invalidate_tool_registry_after_committed_mcp_mutation("mcp tool import")
    if tool_data.source != "mcp_server":
        raise HTTPException(status_code=500, detail="MCP tool import returned a non-MCP source")
    return McpToolImportResponse(
        tool_id=tool_data.id,
        name=tool_data.name,
        description=tool_data.description,
        source=tool_data.source,
        require_approval=True,
        assigned=False,
    )
