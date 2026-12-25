"""MCP management request/response models and shared authorization guards."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import Depends, Path, status
from pydantic import BaseModel, ConfigDict, Field, JsonValue, StrictBool, field_validator

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints.control_plane_permissions import has_resource_scope_for_machine
from agentflow_core.app.endpoints.principal_guards import is_tenant_admin_principal
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.mcp.oauth_config import validate_mcp_oauth_configuration
from agentflow_core.mcp.service import McpService
from agentflow_core.mcp_contract import (
    AuthType,
    CatalogStatus,
    CredentialScope,
    McpCredentialStatus,
    McpServerRecord,
    validate_https_url,
    validate_mcp_display_name,
    validate_mcp_icon,
    validate_mcp_name_segment,
    validate_oauth_scopes_string,
    validate_streamable_http_endpoint,
)
from agentflow_core.observability.enhanced_logger import get_logger
from agentflow_core.provider_catalog.mcp_catalog import (
    McpCatalogNextAction,
    McpCatalogRiskTier,
    McpCatalogStatus,
    McpCatalogTransport,
)
from agentflow_core.security.redaction import redact_text

logger = get_logger()

_MCP_ADMIN_MESSAGE = "Tenant admin permission required for MCP server changes."


_MCP_ADMIN_MACHINE_SCOPES = ("tools:admin", "tools:*")


McpServerIdPath = Annotated[UUID, Path(description="The MCP server id")]


CatalogIdPath = Annotated[
    str, Path(min_length=2, max_length=64, pattern=r"^[a-z][a-z0-9_]{1,63}$", description="The catalog entry id")
]


CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]


WritableAuthType = Literal["none", "static_headers"]


class McpServerCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(description="Stable slug used in imported tool names.")
    display_name: str
    description: str | None = None
    icon: str | None = None
    endpoint_url: str
    auth_type: AuthType = Field(description="Credential mechanism; it fixes who owns credentials.")
    trust_read_only_hints: StrictBool = False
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
    trust_read_only_hints: StrictBool = False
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


class McpCredentialSummary(BaseModel):
    """Connection state of one credential: ``status`` is the read-only connection health."""

    credential_scope: CredentialScope
    user_id: str | None
    auth_type: AuthType
    status: McpCredentialStatus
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
    trust_read_only_hints: bool
    auth_type: AuthType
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
    status: McpCredentialStatus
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

    integration_action_id: str | None = Field(
        default=None, pattern=r"^ia_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
    )
    scopes: str | None = None

    @field_validator("scopes")
    @classmethod
    def validate_requested_scopes(cls, value: str | None) -> str | None:
        return None if value is None else validate_oauth_scopes_string(value)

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
    annotations: dict[str, JsonValue] | None = Field(default=None, description="Untrusted informational server hints.")


class McpDiscovery(BaseModel):
    server_name: str | None
    server_version: str | None
    protocol_version: str
    catalog_digest: str
    tools: list[McpDiscoveredTool]


class McpToolImportRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    remote_tool_name: str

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
    next_action: McpCatalogNextAction
    installable: bool
    risk_tier: McpCatalogRiskTier
    read_write_notes: str
    supports_secretless_discovery: bool
    supports_secretless_oauth_metadata: bool
    validation_notes: str


def _permission_denied(message: str = _MCP_ADMIN_MESSAGE) -> ApiError:
    return ApiError(status.HTTP_403_FORBIDDEN, ErrorCode.MCP_SERVER_ACCESS_DENIED, message)


def _server_not_found(server_id: UUID | str) -> ApiError:
    return ApiError(
        status.HTTP_404_NOT_FOUND,
        ErrorCode.MCP_SERVER_NOT_FOUND,
        f"MCP server '{server_id}' not found.",
        {"mcp_server_id": str(server_id)},
    )


def _server_invalid(exc: Exception) -> ApiError:
    return ApiError(status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.MCP_SERVER_INVALID, redact_text(str(exc)))


async def _is_mcp_admin(current_user: AuthenticatedPrincipal) -> bool:
    return await is_tenant_admin_principal(current_user, detail=_MCP_ADMIN_MESSAGE) and has_resource_scope_for_machine(
        current_user, "tools:write", admin_scopes=_MCP_ADMIN_MACHINE_SCOPES
    )


async def _require_mcp_admin(current_user: AuthenticatedPrincipal) -> None:
    if not await _is_mcp_admin(current_user):
        raise _permission_denied()


def _require_user_principal(current_user: AuthenticatedPrincipal, message: str) -> None:
    if current_user.principal_kind != "human" or current_user.is_runtime_session:
        raise _permission_denied(message)


async def _load_server(server_id: UUID) -> McpServerRecord:
    server = await McpService.get_server(str(server_id))
    if server is None:
        raise _server_not_found(server_id)
    return server


def _require_mcp_oauth_configuration(tenant_id: str) -> None:
    try:
        validate_mcp_oauth_configuration(tenant_id=tenant_id)
    except (ValueError, RuntimeError) as exc:
        logger.warning("MCP OAuth configuration is invalid", event="mcp.oauth_config_invalid", exc_info=True)
        raise ApiError(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            ErrorCode.MCP_OAUTH_NOT_CONFIGURED,
            "MCP OAuth is not configured for this tenant. Ask an administrator to complete the MCP OAuth settings.",
            {"error": redact_text(str(exc), max_chars=500)},
        ) from exc
