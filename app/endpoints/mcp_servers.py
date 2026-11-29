"""MCP server catalog, credential, OAuth connection, discovery, and tool import routes (``/mcp-servers``).

``oauth_callback_router`` serves the OAuth provider redirect target, ``GET /mcp/oauth/callback``.

MCP servers are tenant workspace connections. Agents receive an MCP server's capabilities through its imported
tools, so servers have no agent assignment routes. Errors are ``ApiError`` bodies.
"""

from __future__ import annotations

from datetime import datetime
import json
import secrets
from typing import Annotated, Literal, cast
from urllib.parse import urlencode, urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Response, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, field_validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.api_errors import ApiError, api_error_responses
from app.endpoints.control_plane_permissions import has_resource_scope_for_machine
from app.endpoints.principal_guards import is_tenant_admin_principal
from app.endpoints.shared import get_agent_registry
from app.middleware.auth0_middleware import AuthenticatedPrincipal, get_current_user
from config.settings import local_development_features_enabled, settings
from framework.database.connection import get_database, tenant_context
from framework.execution.scoped_runtime import runtime_resource_is_enabled
from framework.extensions.catalog_exposure import is_tool_exposed_in_catalog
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
    McpServerRecord,
    McpServerSummaryRecord,
    build_agentflow_tool_name,
    index_imported_mcp_tools,
    validate_https_url,
    validate_mcp_display_name,
    validate_mcp_icon,
    validate_mcp_name_segment,
    validate_oauth_scopes_string,
    validate_streamable_http_endpoint,
)
from framework.mcp.oauth_flow import (
    McpOauthFlowError,
    exchange_authorization_pending_completion,
    get_oauth_flow_status,
    mark_oauth_flow_completed,
    mark_oauth_flow_failed,
    peek_oauth_completion_url,
    peek_oauth_state,
    start_authorization,
    tenant_from_direct_callback_state,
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

router = APIRouter(tags=["mcp-servers"])
oauth_callback_router = APIRouter(tags=["mcp-oauth"])
logger = get_logger()

MCP_OAUTH_HANDOFF_MESSAGE_TYPE = "agentflow.mcp_oauth.callback"

_MCP_ADMIN_MESSAGE = "Tenant admin permission required for MCP server changes."
_MCP_ADMIN_MACHINE_SCOPES = ("tools:admin", "tools:*")

McpServerIdPath = Annotated[UUID, Path(description="The MCP server id")]
CatalogIdPath = Annotated[
    str, Path(min_length=2, max_length=64, pattern=r"^[a-z][a-z0-9_]{1,63}$", description="The catalog entry id")
]
CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]


class McpServerCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="Stable slug used in imported tool names.")
    display_name: str
    description: str | None = None
    icon: str | None = None
    endpoint_url: str
    auth_type: AuthType = Field(description="Credential mechanism; it fixes who owns credentials.")
    tenant_context_header: str | None = None
    oauth_issuer: str | None = None
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = Field(default=None, repr=False)
    oauth_scopes: str | None = None
    oauth_resource: str | None = Field(
        default=None, description="OAuth resource indicator. Null uses the MCP endpoint URL."
    )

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

    @field_validator("oauth_issuer")
    @classmethod
    def validate_oauth_issuer(cls, value: str | None) -> str | None:
        return None if value is None else validate_https_url(value, field_name="oauth_issuer")

    @field_validator("oauth_scopes")
    @classmethod
    def validate_oauth_scopes(cls, value: str | None) -> str | None:
        return None if value is None else validate_oauth_scopes_string(value)


class McpServerUpdateRequest(BaseModel):
    """Partial update; only the fields present in the body change."""

    model_config = ConfigDict(extra="forbid")

    display_name: str | None = None
    description: str | None = None
    icon: str | None = None
    endpoint_url: str | None = None
    auth_type: AuthType | None = None
    tenant_context_header: str | None = None
    oauth_issuer: str | None = None
    oauth_client_id: str | None = None
    oauth_client_secret: str | None = Field(default=None, repr=False)
    oauth_scopes: str | None = None
    oauth_resource: str | None = Field(
        default=None, description="OAuth resource indicator. Null uses the MCP endpoint URL."
    )
    available: StrictBool | None = Field(
        default=None, description="Whether the server's tools are offered in runs in this workspace."
    )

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

    @field_validator("oauth_issuer")
    @classmethod
    def validate_oauth_issuer(cls, value: str | None) -> str | None:
        return None if value is None else validate_https_url(value, field_name="oauth_issuer")

    @field_validator("oauth_scopes")
    @classmethod
    def validate_oauth_scopes(cls, value: str | None) -> str | None:
        return None if value is None else validate_oauth_scopes_string(value)


CredentialStatus = Literal["active", "disabled", "needs_reauth"]


class McpCredentialSummary(BaseModel):
    """Connection state of one credential: ``status`` is the read-only connection health."""

    credential_scope: CredentialScope
    user_id: str | None
    auth_type: AuthType
    status: CredentialStatus
    background_safe: bool
    refreshable: bool


class McpServer(BaseModel):
    id: str
    name: str = Field(description="Stable slug used in imported tool names.")
    display_name: str
    description: str | None
    icon: str | None
    endpoint_url: str
    available: bool = Field(description="Whether the server's tools are offered in runs in this workspace.")
    auth_type: AuthType
    allowed_credential_scopes: list[CredentialScope] = Field(description="Derived from ``auth_type``.")
    default_credential_scope: CredentialScope = Field(description="Derived from ``auth_type``.")
    tenant_context_header: str | None
    oauth_issuer: str | None
    oauth_client_id: str | None
    oauth_scopes: str | None
    oauth_resource: str | None = None
    has_oauth_client_secret: bool
    catalog_digest: str | None
    last_discovered_at: datetime | None
    catalog_tool_count: int
    imported_tool_count: int
    credentials: list[McpCredentialSummary] = Field(description="Credentials the caller can see.")


# OAuth credentials are created only by the OAuth connection flow.
WritableAuthType = Literal["none", "static_headers"]


class McpCredentialUpsertRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    credential_scope: CredentialScope
    auth_type: WritableAuthType
    payload: dict[str, JsonValue] | None = Field(default=None, repr=False)
    background_safe: StrictBool = False
    refreshable: StrictBool = False


class McpCredential(BaseModel):
    id: str
    server_id: str
    credential_scope: CredentialScope
    user_id: str | None
    auth_type: AuthType
    status: CredentialStatus
    needs_reauth: bool
    background_safe: bool
    refreshable: bool
    token_expires_at: datetime | None
    created_at: datetime | None
    updated_at: datetime | None


class McpOauthFlow(BaseModel):
    authorization_url: str
    flow_id: str
    expires_at: datetime


class McpOauthFlowStatus(BaseModel):
    status: Literal["pending", "completed", "failed"]


class McpOauthFlowStart(BaseModel):
    model_config = ConfigDict(extra="forbid")

    completion_url: str = Field(
        description=(
            "App page that receives the authorization code from AgentFlow's callback and completes the flow as the "
            "signed-in user. Its origin must be listed in MCP_OAUTH_COMPLETION_ORIGINS."
        )
    )


class McpOauthFlowCompletion(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str = Field(min_length=1, description="Authorization code the provider returned to the callback.")


class McpDiscoveredTool(BaseModel):
    remote_tool_name: str
    title: str | None
    description: str | None
    input_schema: dict[str, JsonValue]
    output_schema: dict[str, JsonValue] | None
    tool_digest: str
    imported_tool_id: str | None
    imported_tool_name: str | None
    imported_available: bool = Field(description="Whether the imported tool is available in this workspace.")
    catalog_status: CatalogStatus | None


class McpDiscovery(BaseModel):
    server_name: str
    server_version: str | None
    protocol_version: str
    catalog_digest: str
    tools: list[McpDiscoveredTool]


class McpToolImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    remote_tool_name: str
    credential_scope_policy: CredentialScopePolicy

    @field_validator("remote_tool_name")
    @classmethod
    def validate_remote_tool_name(cls, value: str) -> str:
        return validate_mcp_name_segment(value, field_name="remote_tool_name")


class McpImportedTool(BaseModel):
    id: str = Field(description="The imported tool's id.")
    name: str
    description: str | None
    source: Literal["mcp_server"]


class McpCatalogEntry(BaseModel):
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


def _permission_denied(message: str = _MCP_ADMIN_MESSAGE) -> ApiError:
    return ApiError(status.HTTP_403_FORBIDDEN, "permission_denied", message)


def _server_not_found(server_id: UUID | str) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND,
        "mcp_server_not_found",
        f"MCP server '{server_id}' not found.",
        {"mcp_server_id": str(server_id)},
    )


def _server_invalid(exc: Exception) -> ApiError:
    return ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, "mcp_server_invalid", redact_text(str(exc)))


async def _is_mcp_admin(current_user: AuthenticatedPrincipal) -> bool:
    return await is_tenant_admin_principal(current_user, detail=_MCP_ADMIN_MESSAGE) and has_resource_scope_for_machine(
        current_user, "tools:write", admin_scopes=_MCP_ADMIN_MACHINE_SCOPES
    )


async def _require_mcp_admin(current_user: AuthenticatedPrincipal) -> None:
    if not await _is_mcp_admin(current_user):
        raise _permission_denied()


def _require_user_principal(current_user: AuthenticatedPrincipal, message: str) -> None:
    if current_user.principal_kind != "human":
        raise _permission_denied(message)


async def _load_server(server_id: UUID) -> McpServerRecord:
    server = await McpService.get_server(str(server_id))
    if server is None:
        raise _server_not_found(server_id)
    return server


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
        raise ApiError(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            "tool_registry_invalidation_failed",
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
        )


async def _import_mcp_discovery(
    *,
    server: McpServerRecord,
    discovery: McpDiscoveryResult,
    credential_scope: CredentialScope,
    actor_user_id: str,
) -> list[str]:
    credential_scope_policy = "tenant_required" if credential_scope == "tenant" else "user_required"
    provisioned = await McpService.import_catalog_tools(
        server=server,
        discovery=discovery,
        created_by_user_id=actor_user_id,
        credential_scope_policy=credential_scope_policy,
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
    if not server.available:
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
        return await _import_mcp_discovery(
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
            discovery = await McpService.discover_user_tools(
                server.id,
                user_id=credential.user_id,
                credential_grant_id=credential.oauth_grant_id,
                headers=headers,
            )
            await _import_mcp_discovery(
                server=server,
                discovery=discovery,
                credential_scope="user",
                actor_user_id=actor_user_id,
            )
            return
        discovery = await McpService.discover_server(server.id, headers=headers)
        await _import_mcp_discovery(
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


async def _complete_user_oauth_projection(
    *,
    state: str,
    server: McpServerRecord,
    credential: McpCredentialRecord,
    user_id: str,
    headers: dict[str, str],
) -> tuple[McpCredentialRecord, McpDiscoveryResult]:
    """Store neutral catalog metadata and one grant's access projection atomically."""
    if credential.oauth_grant_id is None:
        raise McpServiceError("OAuth credential is missing its grant identity")
    discovery = await McpService.discover_url(server.endpoint_url, headers=headers)
    async with (await get_database()).async_session_factory() as raw_session:
        db_session = cast(AsyncSession, raw_session)
        await McpService.merge_user_discovery_into_catalog(
            server.id,
            discovery=discovery,
            session=db_session,
            expected_server=server,
        )
        await McpService.replace_user_tool_access(
            server_id=server.id,
            user_id=user_id,
            credential_grant_id=credential.oauth_grant_id,
            discovery=discovery,
            session=db_session,
        )
        activated_credential = await McpService.activate_oauth_grant(
            server_id=server.id,
            credential_id=credential.id,
            oauth_grant_id=credential.oauth_grant_id,
            session=db_session,
        )
        await mark_oauth_flow_completed(state=state, session=db_session)
        await db_session.commit()
    return activated_credential, discovery


async def _import_user_mcp_tools_best_effort(
    *,
    server: McpServerRecord,
    discovery: McpDiscoveryResult,
    user_id: str,
) -> None:
    """Register neutral MCP definitions without turning them into tenant access."""
    try:
        await _import_mcp_discovery(
            server=server,
            discovery=discovery,
            credential_scope="user",
            actor_user_id=user_id,
        )
    except Exception:  # noqa: BLE001 - OAuth grant and projection are already committed
        logger.exception("MCP OAuth completed but user-scoped tool definitions could not be provisioned")


async def _disable_failed_user_oauth_grant(*, server: McpServerRecord, credential: McpCredentialRecord) -> None:
    """Best-effort fail closed without disabling a newer concurrent reconnect."""
    if credential.oauth_grant_id is None:
        return
    try:
        await McpService.set_oauth_grant_needs_reauth(
            server_id=server.id,
            credential_id=credential.id,
            oauth_grant_id=credential.oauth_grant_id,
        )
    except Exception:  # noqa: BLE001 - preserve the original callback/exchange failure
        logger.exception("Failed to disable unusable MCP OAuth grant")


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
        )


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


def _visible_catalog_manifest(catalog_id: str) -> McpCatalogManifest:
    manifest = get_mcp_catalog_manifest(catalog_id)
    if manifest is None or not manifest.installable:
        raise ApiError(
            status.HTTP_404_NOT_FOUND,
            "mcp_catalog_entry_not_found",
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
        status="disabled" if credential.status == "pending_projection" else credential.status,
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
        status="disabled" if credential.status == "pending_projection" else credential.status,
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
        allowed_credential_scopes=list(server.allowed_credential_scopes),
        default_credential_scope=server.default_credential_scope,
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


async def _list_server_responses(
    current_user: AuthenticatedPrincipal,
    *,
    server_id: str | None = None,
    name: str | None = None,
    include_unavailable: bool,
) -> list[McpServer]:
    """Servers with imported tool counts and visible credentials, read in one session with batched lookups."""
    db = await get_database()
    async with db.async_session_factory() as session:
        servers = await McpService.list_server_summaries(
            server_id=server_id, name=name, include_unavailable=include_unavailable, session=session
        )
        server_ids = [server.id for server in servers]
        imported_tool_counts = await McpService.count_imported_tools_by_server(server_ids, session=session)
        credential_summaries = await McpService.list_visible_credential_summaries_by_server(
            server_ids=server_ids,
            user_id=current_user.user_id or None,
            session=session,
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
async def list_mcp_catalog(current_user: CurrentUser) -> list[McpCatalogEntry]:
    await _require_mcp_admin(current_user)
    return [_catalog_response(manifest) for manifest in list_mcp_catalog_manifests() if manifest.installable]


@router.post(
    "/mcp-servers/catalog/{catalog_id}/install",
    response_model=McpServer,
    summary="Install a catalog entry as an MCP server",
    responses=api_error_responses(403, 404, 409, 422),
)
async def install_mcp_catalog_entry(catalog_id: CatalogIdPath, current_user: CurrentUser) -> McpServer:
    """Create the entry's server, or reset an existing server of the same name to the entry's definition."""
    await _require_mcp_admin(current_user)
    manifest = _visible_catalog_manifest(catalog_id)
    if manifest.endpoint_url is None or manifest.server_name is None or manifest.auth_type is None:
        raise ValueError(f"Installable MCP catalog entry '{catalog_id}' is missing install metadata")
    existing = await McpService.list_server_summaries(name=manifest.server_name, include_unavailable=True)
    try:
        if not existing:
            server = await McpService.create_server(
                name=manifest.server_name,
                display_name=manifest.display_name,
                description=manifest.description,
                icon=manifest.icon,
                endpoint_url=manifest.endpoint_url,
                auth_type=manifest.auth_type,
                allowed_credential_scopes=manifest.allowed_credential_scopes,
                default_credential_scope=manifest.default_credential_scope,
                tenant_context_header=manifest.tenant_context_header,
            )
        else:
            updated = await McpService.update_server(
                existing[0].id,
                display_name=manifest.display_name,
                description=manifest.description,
                icon=manifest.icon,
                endpoint_url=manifest.endpoint_url,
                auth_type=manifest.auth_type,
                tenant_context_header=manifest.tenant_context_header,
                available=True,
            )
            if updated is None:
                raise _server_not_found(existing[0].id)
            server = updated
    except IntegrityError as exc:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            "mcp_server_name_taken",
            f"MCP server '{manifest.server_name}' already exists.",
        ) from exc
    except McpServiceError as exc:
        raise _server_invalid(exc) from exc

    provisioned = await _import_existing_mcp_catalog_after_server_save(server=server, current_user=current_user)
    if not provisioned:
        _invalidate_tool_registry_after_committed_mcp_mutation("mcp catalog install")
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
) -> list[McpServer]:
    await _require_mcp_admin(current_user)
    return await _list_server_responses(current_user, name=name, include_unavailable=include_unavailable)


@router.post(
    "/mcp-servers",
    response_model=McpServer,
    status_code=status.HTTP_201_CREATED,
    summary="Create an MCP server",
    responses=api_error_responses(403, 409, 422),
)
async def create_mcp_server(request: McpServerCreateRequest, current_user: CurrentUser) -> McpServer:
    await _require_mcp_admin(current_user)
    credential_scope: CredentialScope = "user" if request.auth_type == "oauth" else "tenant"
    try:
        server = await McpService.create_server(
            name=request.name,
            display_name=request.display_name,
            description=request.description,
            icon=request.icon,
            endpoint_url=request.endpoint_url,
            auth_type=request.auth_type,
            allowed_credential_scopes=(credential_scope,),
            default_credential_scope=credential_scope,
            tenant_context_header=request.tenant_context_header,
            oauth_issuer=request.oauth_issuer,
            oauth_client_id=request.oauth_client_id,
            oauth_client_secret=request.oauth_client_secret,
            oauth_scopes=request.oauth_scopes,
            oauth_resource=request.oauth_resource,
        )
    except IntegrityError as exc:
        raise ApiError(
            status.HTTP_409_CONFLICT, "mcp_server_name_taken", f"MCP server '{request.name}' already exists."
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
    responses=api_error_responses(403, 404, 422),
)
async def update_mcp_server(
    mcp_server_id: McpServerIdPath, request: McpServerUpdateRequest, current_user: CurrentUser
) -> McpServer:
    await _require_mcp_admin(current_user)
    await _load_server(mcp_server_id)
    try:
        server = await McpService.update_server(
            str(mcp_server_id), **{field: getattr(request, field) for field in request.model_fields_set}
        )
    except McpServiceError as exc:
        raise _server_invalid(exc) from exc
    if server is None:
        raise _server_not_found(mcp_server_id)
    provisioned = await _import_existing_mcp_catalog_after_server_save(server=server, current_user=current_user)
    if not provisioned:
        _invalidate_tool_registry_after_committed_mcp_mutation("mcp server update")
    return await _server_detail(server.id, current_user)


@router.delete(
    "/mcp-servers/{mcp_server_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Delete an MCP server and its imported tools",
    responses=api_error_responses(403, 404, 422),
)
async def delete_mcp_server(mcp_server_id: McpServerIdPath, current_user: CurrentUser) -> Response:
    await _require_mcp_admin(current_user)
    try:
        deleted_tool_count = await McpService.delete_server(str(mcp_server_id))
    except McpServiceError as exc:
        raise _server_invalid(exc) from exc
    if deleted_tool_count is None:
        raise _server_not_found(mcp_server_id)
    _invalidate_tool_registry_after_committed_mcp_mutation("mcp server delete")
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@router.post(
    "/mcp-servers/{mcp_server_id}/credentials",
    response_model=McpCredential,
    summary="Create or replace a credential for the server",
    responses=api_error_responses(403, 404, 422),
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
        raise ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, "mcp_credential_invalid", redact_text(str(exc))) from exc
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
async def list_mcp_credentials(mcp_server_id: McpServerIdPath, current_user: CurrentUser) -> list[McpCredential]:
    await _require_mcp_admin(current_user)
    await _load_server(mcp_server_id)
    credentials = await McpService.list_credentials(
        server_id=str(mcp_server_id), user_id=None, include_all_user_credentials=True
    )
    return [_credential_response(credential) for credential in credentials]


@router.get(
    "/mcp-servers/{mcp_server_id}/credentials/self",
    response_model=list[McpCredential],
    summary="List the caller's own credentials for the server",
    responses=api_error_responses(403, 404),
)
async def list_self_mcp_credentials(mcp_server_id: McpServerIdPath, current_user: CurrentUser) -> list[McpCredential]:
    """The caller's own user-scoped credential (zero or one), so the owning user can see and revoke a grant."""
    _require_user_principal(current_user, "User MCP credentials require a user principal.")
    await _load_server(mcp_server_id)
    user_id = current_user.user_id
    credentials = await McpService.list_credentials(server_id=str(mcp_server_id), user_id=user_id)
    return [
        _credential_response(credential)
        for credential in credentials
        if credential.credential_scope == "user" and credential.user_id == user_id
    ]


@router.delete(
    "/mcp-servers/{mcp_server_id}/credentials/{credential_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    response_class=Response,
    summary="Delete a credential",
    responses=api_error_responses(403, 404),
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
    await _load_server(mcp_server_id)
    credential = await McpService.get_credential(
        server_id=str(mcp_server_id),
        credential_id=str(credential_id),
        user_id=None if is_admin else current_user.user_id,
        include_all_user_credentials=is_admin,
    )
    if credential is None:
        raise ApiError(
            status.HTTP_404_NOT_FOUND,
            "mcp_credential_not_found",
            f"MCP credential '{credential_id}' not found.",
            {"credential_id": str(credential_id)},
        )
    if not is_admin and (credential.credential_scope != "user" or credential.user_id != current_user.user_id):
        raise _permission_denied("Only tenant admins can delete tenant MCP credentials.")
    await McpService.delete_credential(server_id=str(mcp_server_id), credential_id=credential.id)
    return Response(status_code=status.HTTP_204_NO_CONTENT)


def _oauth_redirect_uri() -> str:
    try:
        redirect_uri = validate_redirect_uri(
            settings.MCP_OAUTH_PUBLIC_CALLBACK_URL,
            allowed_origins_raw=settings.MCP_OAUTH_ALLOWED_REDIRECT_ORIGINS,
        )
        if not local_development_features_enabled():
            redirect_uri = validate_https_url(redirect_uri, field_name="MCP_OAUTH_PUBLIC_CALLBACK_URL")
    except (McpOauthFlowError, ValueError) as exc:
        raise ApiError(status.HTTP_503_SERVICE_UNAVAILABLE, "mcp_oauth_not_configured", redact_text(str(exc))) from exc
    return redirect_uri


def _oauth_completion_url(completion_url: str) -> str:
    if not settings.MCP_OAUTH_COMPLETION_ORIGINS.strip():
        raise ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            "mcp_oauth_not_configured",
            "MCP OAuth completion origins are not configured; set MCP_OAUTH_COMPLETION_ORIGINS",
        )
    try:
        validated = validate_redirect_uri(
            completion_url,
            allowed_origins_raw=settings.MCP_OAUTH_COMPLETION_ORIGINS,
        )
        if not local_development_features_enabled():
            validated = validate_https_url(validated, field_name="completion_url")
    except (McpOauthFlowError, ValueError) as exc:
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, "mcp_oauth_completion_url_invalid", redact_text(str(exc))
        ) from exc
    return validated


@router.post(
    "/mcp-servers/{mcp_server_id}/oauth-flows",
    response_model=McpOauthFlow,
    status_code=status.HTTP_201_CREATED,
    summary="Start the caller's OAuth connection to the server",
    responses=api_error_responses(403, 404, 409, 422, 503),
)
async def start_mcp_oauth_flow(
    mcp_server_id: McpServerIdPath, body: McpOauthFlowStart, current_user: CurrentUser
) -> McpOauthFlow:
    """Start a user-owned OAuth flow.

    The provider redirects to AgentFlow's callback (``/mcp/oauth/callback``), which hands the code to
    ``completion_url``; the app then completes the flow as the signed-in user.
    """
    _require_user_principal(current_user, "User MCP OAuth flows require a user principal.")
    server = await _load_server(mcp_server_id)
    if not runtime_resource_is_enabled(
        current_user, resource_type="mcp_server", resource_id=server.id, resource_name=server.name
    ):
        raise _permission_denied("This MCP server is not available in the current context.")
    if not server.available:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            "mcp_server_unavailable",
            f"MCP server '{server.name}' is not available.",
            {"mcp_server_id": server.id},
        )
    if server.auth_type != "oauth":
        raise ApiError(
            status.HTTP_409_CONFLICT,
            "mcp_server_not_oauth",
            f"MCP server '{server.name}' does not use OAuth.",
            {"mcp_server_id": server.id},
        )
    redirect_uri = _oauth_redirect_uri()
    completion_url = _oauth_completion_url(body.completion_url)
    try:
        result = await start_authorization(
            server=server,
            credential_scope="user",
            user_id=current_user.user_id,
            redirect_uri=redirect_uri,
            completion_url=completion_url,
            direct_callback_tenant=current_user.tenant_name,
        )
    except (McpOauthFlowError, McpServiceError) as exc:
        raise ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, "mcp_oauth_failed", redact_text(str(exc))) from exc
    return McpOauthFlow(authorization_url=result.authorization_url, flow_id=result.state, expires_at=result.expires_at)


@router.get(
    "/mcp-servers/{mcp_server_id}/oauth-flows/{flow_id}",
    response_model=McpOauthFlowStatus,
    summary="Get the status of the caller's OAuth connection flow",
    responses=api_error_responses(403, 404),
)
async def get_mcp_oauth_flow(
    mcp_server_id: McpServerIdPath,
    flow_id: Annotated[str, Path(description="The flow id returned when the flow started")],
    current_user: CurrentUser,
) -> McpOauthFlowStatus:
    _require_user_principal(current_user, "MCP OAuth flow status requires a user principal.")
    await _load_server(mcp_server_id)
    binding = await get_oauth_flow_status(state=flow_id)
    if binding is None or binding.server_id != str(mcp_server_id):
        raise ApiError(status.HTTP_404_NOT_FOUND, "mcp_oauth_flow_not_found", "MCP OAuth flow not found or expired.")
    if binding.user_id != current_user.user_id or binding.credential_scope != "user":
        raise _permission_denied("Only the initiating user can view this MCP OAuth flow.")
    return McpOauthFlowStatus(status=binding.flow_status)


def _oauth_page_headers(*, script_nonce: str | None) -> dict[str, str]:
    content_security_policy = "default-src 'none'; frame-ancestors 'none'"
    if script_nonce is not None:
        content_security_policy += f"; script-src 'nonce-{script_nonce}'"
    return {
        "Cache-Control": "no-store",
        "Content-Security-Policy": content_security_policy,
        "Referrer-Policy": "no-referrer",
        "X-Content-Type-Options": "nosniff",
    }


def _oauth_page_body(*, title: str, message: str, script: str = "") -> str:
    return (
        "<!doctype html><html><head><meta charset='utf-8'><meta name='viewport' "
        "content='width=device-width,initial-scale=1'><title>" + title + "</title></head>"
        "<body><main><h1>" + title + "</h1><p>" + message + "</p></main>" + script + "</body></html>"
    )


def _oauth_callback_failure_page() -> HTMLResponse:
    return HTMLResponse(
        _oauth_page_body(title="Connection failed", message="Return to the app and try connecting again."),
        status_code=400,
        headers=_oauth_page_headers(script_nonce=None),
    )


def _oauth_handoff_page(*, completion_url: str, mcp_server_id: str, flow_id: str, code: str) -> HTMLResponse:
    """Hand ``code`` and the flow id to the app, which completes the flow as the authenticated initiating user.

    An opener receives a message restricted to the completion URL's origin; otherwise the page navigates to the
    completion URL with the values in its fragment, which browsers never send to servers or in referrers.
    """
    handoff = {
        "type": MCP_OAUTH_HANDOFF_MESSAGE_TYPE,
        "mcp_server_id": mcp_server_id,
        "flow_id": flow_id,
        "code": code,
    }
    parsed_completion_url = urlsplit(completion_url)
    target_origin = f"{parsed_completion_url.scheme}://{parsed_completion_url.netloc}"
    redirect = completion_url + "#" + urlencode({k: v for k, v in handoff.items() if k != "type"})
    data = (
        json.dumps({"message": handoff, "origin": target_origin, "redirect": redirect})
        .replace("<", "\\u003c")
        .replace(">", "\\u003e")
        .replace("&", "\\u0026")
    )
    script_nonce = secrets.token_urlsafe(16)
    script = (
        f"<script nonce='{script_nonce}'>const d={data};"
        "if(window.opener&&!window.opener.closed){window.opener.postMessage(d.message,d.origin);window.close();}"
        "else{window.location.replace(d.redirect);}</script>"
    )
    return HTMLResponse(
        _oauth_page_body(
            title="Finishing connection", message="Returning to the app to finish connecting.", script=script
        ),
        status_code=200,
        headers=_oauth_page_headers(script_nonce=script_nonce),
    )


@oauth_callback_router.get(
    "/mcp/oauth/callback",
    response_class=HTMLResponse,
    name="complete_direct_mcp_oauth_callback",
    summary="OAuth provider callback for MCP server connections",
)
async def complete_direct_mcp_oauth_callback(
    state: str = Query(...),
    code: str | None = Query(default=None),
    error: str | None = Query(default=None),
) -> HTMLResponse:
    """The OAuth provider redirect target for MCP server connections.

    Its URL is registered with OAuth providers and configured as ``MCP_OAUTH_PUBLIC_CALLBACK_URL``. The callback is
    unauthenticated, so it never accepts a grant: it hands ``code`` and the flow id to the app's completion URL, and
    ``POST /mcp-servers/{mcp_server_id}/oauth-flows/{flow_id}/complete`` accepts the grant only for the authenticated
    user who started the flow.
    """
    tenant = tenant_from_direct_callback_state(state)
    if tenant is None:
        return _oauth_callback_failure_page()
    async with tenant_context(tenant):
        binding = await peek_oauth_state(state=state)
        if binding is None or binding.credential_scope != "user" or binding.user_id is None:
            return _oauth_callback_failure_page()
        if error is not None or not code:
            await mark_oauth_flow_failed(
                state=state,
                reason="provider_denied" if error else "invalid_callback",
                only_unconsumed=True,
            )
            return _oauth_callback_failure_page()
        completion_url = await peek_oauth_completion_url(state=state)
        if completion_url is None:
            await mark_oauth_flow_failed(state=state, reason="invalid_callback", only_unconsumed=True)
            return _oauth_callback_failure_page()
    return _oauth_handoff_page(
        completion_url=completion_url,
        mcp_server_id=binding.server_id,
        flow_id=state,
        code=code,
    )


@router.post(
    "/mcp-servers/{mcp_server_id}/oauth-flows/{flow_id}/complete",
    response_model=McpOauthFlowStatus,
    summary="Complete the caller's OAuth connection with the provider's authorization code",
    responses=api_error_responses(403, 404, 409, 422),
)
async def complete_mcp_oauth_flow(
    mcp_server_id: McpServerIdPath,
    flow_id: Annotated[str, Path(description="The flow id returned when the flow started")],
    body: McpOauthFlowCompletion,
    current_user: CurrentUser,
) -> McpOauthFlowStatus:
    """Accept the grant only when the authenticated caller is the user who started the flow."""
    _require_user_principal(current_user, "MCP OAuth completion requires a user principal.")
    server = await _load_server(mcp_server_id)
    binding = await get_oauth_flow_status(state=flow_id)
    if binding is None or binding.server_id != str(mcp_server_id):
        raise ApiError(status.HTTP_404_NOT_FOUND, "mcp_oauth_flow_not_found", "MCP OAuth flow not found or expired.")
    if binding.user_id != current_user.user_id or binding.credential_scope != "user":
        raise _permission_denied("Only the initiating user can complete this MCP OAuth flow.")
    if binding.flow_status != "pending":
        raise ApiError(
            status.HTTP_409_CONFLICT,
            "mcp_oauth_flow_not_pending",
            f"MCP OAuth flow is already {binding.flow_status}.",
            {"status": binding.flow_status},
        )
    if server.auth_type != "oauth":
        await mark_oauth_flow_failed(state=flow_id, reason="invalid_callback", only_unconsumed=True)
        raise ApiError(
            status.HTTP_409_CONFLICT,
            "mcp_server_not_oauth",
            f"MCP server '{server.name}' does not use OAuth.",
            {"mcp_server_id": server.id},
        )
    completed_credential: McpCredentialRecord | None = None
    try:
        result = await exchange_authorization_pending_completion(
            server=server,
            credential_scope="user",
            user_id=current_user.user_id,
            code=body.code,
            state=flow_id,
            redirect_uri=binding.redirect_uri,
            background_safe=False,
        )
        completed_credential = result.credential
        headers = headers_for_credential(
            result.credential,
            credential_scope="user",
            supports_async=False,
            tenant_id=current_user.tenant_name,
            tenant_context_header=server.tenant_context_header,
            allow_pending_projection=True,
        )
        _, discovery = await _complete_user_oauth_projection(
            state=flow_id,
            server=server,
            credential=result.credential,
            user_id=current_user.user_id,
            headers=headers,
        )
    except Exception as exc:
        logger.exception("MCP OAuth completion exchange failed")
        if completed_credential is not None:
            await _disable_failed_user_oauth_grant(server=server, credential=completed_credential)
        try:
            await mark_oauth_flow_failed(
                state=flow_id,
                reason="exchange_failed",
                only_unconsumed=completed_credential is None,
            )
        except Exception:
            logger.exception("Failed to persist terminal MCP OAuth flow failure")
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_CONTENT,
            "mcp_oauth_failed",
            "The MCP OAuth connection could not be completed. Start the connection again.",
        ) from exc
    await _import_user_mcp_tools_best_effort(server=server, discovery=discovery, user_id=current_user.user_id)
    try:
        _invalidate_tool_registry_after_committed_mcp_mutation("mcp oauth completion")
    except Exception:
        logger.exception("MCP OAuth completed but tool registry invalidation failed")
    return McpOauthFlowStatus(status="completed")


@router.post(
    "/mcp-servers/{mcp_server_id}/test",
    response_model=McpDiscovery,
    summary="Connect to the server and refresh its tool catalog",
    responses=api_error_responses(403, 404, 409, 422),
)
async def test_mcp_server(mcp_server_id: McpServerIdPath, current_user: CurrentUser) -> McpDiscovery:
    """Discover the server's tools with its default credential, importing catalog tools that are new."""
    await _require_mcp_admin(current_user)
    server = await _load_server(mcp_server_id)
    credential_scope = server.default_credential_scope
    if credential_scope == "user":
        _require_user_principal(current_user, "User MCP discovery requires a user principal.")
    try:
        discovery = await _discover(server=server, credential_scope=credential_scope, current_user=current_user)
    except (McpTokenRefreshError, McpClientError, McpServiceError) as exc:
        raise ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, "mcp_discovery_failed", redact_text(str(exc))) from exc
    provisioned = await _import_mcp_discovery(
        server=server,
        discovery=discovery,
        credential_scope=credential_scope,
        actor_user_id=current_user.user_id,
    )
    if not provisioned:
        await _invalidate_mcp_catalog_caches(server.id)
    return await _discovery_response(discovery, server=server)


async def _discover(
    *, server: McpServerRecord, credential_scope: CredentialScope, current_user: AuthenticatedPrincipal
) -> McpDiscoveryResult:
    """Run remote discovery; an OAuth 401 marks the grant ``needs_reauth`` and raises ``McpReauthRequiredError``."""
    credential: McpCredentialRecord | None = None
    user_id = current_user.user_id if credential_scope == "user" else None
    if server.auth_type == "none":
        headers: dict[str, str] = {}
        if server.tenant_context_header:
            headers[server.tenant_context_header] = current_user.tenant_name
    else:
        credential = await McpService.get_runtime_credential(
            server_id=server.id, credential_scope=credential_scope, user_id=user_id
        )
        if credential is None:
            raise McpServiceError(f"MCP {credential_scope} credential is not configured for server '{server.name}'")
        if credential.auth_type == "oauth" and credential.status == "needs_reauth":
            raise McpReauthRequiredError(
                server_id=server.id, server_name=server.name, credential_scope=credential_scope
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
                server_id=server.id, server_name=server.name, credential_scope=credential_scope
            ) from exc
        raise


@router.post(
    "/mcp-servers/{mcp_server_id}/import-tools",
    response_model=McpImportedTool,
    status_code=status.HTTP_201_CREATED,
    summary="Import one tool from the server's discovered catalog",
    responses=api_error_responses(403, 404, 409, 422),
)
async def import_mcp_tool(
    mcp_server_id: McpServerIdPath, request: McpToolImportRequest, current_user: CurrentUser
) -> McpImportedTool:
    await _require_mcp_admin(current_user)
    await _load_server(mcp_server_id)
    try:
        tool_data = await McpService.import_tool(
            server_id=str(mcp_server_id),
            remote_tool_name=request.remote_tool_name,
            created_by_user_id=current_user.user_id,
            credential_scope_policy=request.credential_scope_policy,
            catalog_status="active",
        )
    except IntegrityError as exc:
        raise ApiError(
            status.HTTP_409_CONFLICT,
            "mcp_tool_already_imported",
            f"MCP tool '{request.remote_tool_name}' is already imported.",
        ) from exc
    except McpServiceError as exc:
        raise ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, "mcp_tool_import_invalid", redact_text(str(exc))) from exc
    _invalidate_tool_registry_after_committed_mcp_mutation("mcp tool import")
    if tool_data.source != "mcp_server":
        raise ValueError(f"MCP tool import returned source {tool_data.source!r}")
    return McpImportedTool(
        id=tool_data.id, name=tool_data.name, description=tool_data.description, source=tool_data.source
    )
