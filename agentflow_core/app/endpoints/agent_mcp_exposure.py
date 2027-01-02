"""Tenant-admin management of an agent's MCP server exposure."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Path, Query, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from agentflow_core.agent_mcp.contract import (
    AGENT_MCP_TOOL_NAMES,
    AgentMcpToolName,
    agent_mcp_resource_url,
    default_server_name,
)
from agentflow_core.agent_mcp.exposure_service import (
    AgentMcpExposure,
    AgentMcpExposureView,
    delete_agent_mcp_exposure,
    load_agent_mcp_exposure_view,
    upsert_agent_mcp_exposure,
    validate_enabled_tools,
    validate_server_name,
)
from agentflow_core.agent_mcp.grant_service import GrantOwner, list_user_connected_apps, revoke_user_connected_app
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import AGENT_RESOURCE_ADMIN, HUMAN_USER, authorize
from agentflow_core.app.endpoints.legacy_offset import DEPRECATED_OFFSET, legacy_offset
from agentflow_core.app.endpoints.principal_guards import require_tenant_admin_principal, require_user_principal
from agentflow_core.app.mcp_server.delegation import end_upstream_session
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.config.agent_mcp_login import accepts_unrecorded_login_issuer, agent_mcp_login_issuer
from agentflow_core.config.settings import settings
from agentflow_core.database.admin_audit_store import record_audit_event
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.listing_cursor import decode_timestamp_cursor, encode_timestamp_cursor, listing_context
from agentflow_core.utils.principal_ref import normalize_issuer
from agentflow_core.utils.validation import is_exact_str

_ADMIN_MESSAGE = "Tenant admin permission required for agent changes."

router = APIRouter(tags=["agent-mcp-server"], dependencies=[Depends(get_current_user)])


class AgentMcpExposureUpdate(BaseModel):
    """Full replacement of an agent's MCP exposure."""

    model_config = ConfigDict(extra="forbid")

    enabled: bool
    enabled_tools: list[AgentMcpToolName] = Field(min_length=1)
    server_name: str
    instructions: str | None = Field(default=None, max_length=4000)

    @field_validator("enabled_tools")
    @classmethod
    def _validate_tools(cls, value: list[str]) -> list[str]:
        return list(validate_enabled_tools(value))

    @field_validator("server_name")
    @classmethod
    def _validate_server_name(cls, value: str) -> str:
        return validate_server_name(value)

    @field_validator("instructions")
    @classmethod
    def _validate_instructions(cls, value: str | None) -> str | None:
        if value is not None and not is_exact_str(value):
            raise ValueError("instructions must be non-empty without leading or trailing whitespace, or null")
        return value


class AgentMcpInstallSnippets(BaseModel):
    claude_code: str
    claude_desktop_connector_url: str
    json_config: dict


class AgentMcpExposureResponse(BaseModel):
    agent_id: str
    server_available: bool = Field(description="Whether agent MCP servers are enabled in this deployment.")
    enabled: bool
    enabled_tools: list[AgentMcpToolName]
    available_tools: list[AgentMcpToolName]
    server_name: str
    instructions: str | None
    url: str | None = Field(
        description="MCP server URL. Null until the exposure exists, or when the deployment has no MCP server."
    )
    install: AgentMcpInstallSnippets | None
    updated_at: datetime | None
    updated_by_user_id: str | None


async def _require_admin(current_user: AuthenticatedPrincipal) -> None:
    if current_user.is_runtime_session:
        raise ApiError(403, ErrorCode.AGENT_ADMIN_REQUIRED, _ADMIN_MESSAGE)
    await require_tenant_admin_principal(current_user, detail=_ADMIN_MESSAGE)


async def _require_exposure_view(agent_ref: str) -> AgentMcpExposureView:
    """Resolve the agent and its exposure with a single checkout (read-path budget)."""
    if not agent_ref or agent_ref != agent_ref.strip():
        raise ApiError(400, ErrorCode.AGENT_ID_REQUIRED, "Agent ID is required")
    view = await load_agent_mcp_exposure_view(agent_ref)
    if view is None:
        raise ApiError(404, ErrorCode.AGENT_NOT_FOUND, f"Agent with ID '{agent_ref}' not found")
    return view


def _response(*, agent_db_id: str, agent_name: str, exposure: AgentMcpExposure | None) -> AgentMcpExposureResponse:
    base_url = (settings.AGENT_MCP_PUBLIC_BASE_URL or "").strip().rstrip("/")
    server_available = settings.AGENT_MCP_SERVER_ENABLED and bool(base_url)
    server_name = exposure.server_name if exposure else default_server_name(agent_name)
    # The URL exists once the exposure does; it carries no tenant (the access token does).
    url = agent_mcp_resource_url(base_url, exposure.public_id) if server_available and exposure else None
    install = (
        AgentMcpInstallSnippets(
            claude_code=f"claude mcp add --transport http {server_name} {url}",
            claude_desktop_connector_url=url,
            json_config={"mcpServers": {server_name: {"type": "http", "url": url}}},
        )
        if url
        else None
    )
    return AgentMcpExposureResponse(
        agent_id=agent_db_id,
        server_available=server_available,
        enabled=bool(exposure and exposure.enabled),
        enabled_tools=list(exposure.enabled_tools) if exposure else [],
        available_tools=list(AGENT_MCP_TOOL_NAMES),
        server_name=server_name,
        instructions=exposure.instructions if exposure else None,
        url=url,
        install=install,
        updated_at=exposure.updated_at if exposure else None,
        updated_by_user_id=exposure.updated_by_user_id if exposure else None,
    )


@router.get("/agents/{agent_id}/mcp-server", response_model=AgentMcpExposureResponse)
async def get_agent_mcp_server(
    agent_id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = Depends(get_current_user),
) -> AgentMcpExposureResponse:
    """Show whether this agent is exposed as an MCP server, with its URL and install snippets."""
    await _require_admin(current_user)
    view = await _require_exposure_view(agent_id)
    return _response(agent_db_id=view.agent_id, agent_name=view.agent_name, exposure=view.exposure)


@router.put("/agents/{agent_id}/mcp-server", response_model=AgentMcpExposureResponse)
async def put_agent_mcp_server(
    update: AgentMcpExposureUpdate,
    agent_id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = authorize(AGENT_RESOURCE_ADMIN, detail=_ADMIN_MESSAGE),
) -> AgentMcpExposureResponse:
    """Enable, disable, or reconfigure this agent's MCP server (full replacement)."""
    view = await _require_exposure_view(agent_id)
    agent_db_id, agent_name, before = view.agent_id, view.agent_name, view.exposure
    exposure = await upsert_agent_mcp_exposure(
        agent_id=agent_db_id,
        enabled=update.enabled,
        enabled_tools=validate_enabled_tools(update.enabled_tools),
        server_name=update.server_name,
        instructions=update.instructions,
        user_id=current_user.user_id,
    )
    response = _response(agent_db_id=agent_db_id, agent_name=agent_name, exposure=exposure)
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_kind=current_user.principal_kind,
        action="agent.mcp_server.update",
        resource_type="agent",
        resource_id=agent_db_id,
        before=_response(agent_db_id=agent_db_id, agent_name=agent_name, exposure=before).model_dump(mode="json")
        if before
        else None,
        after=response.model_dump(mode="json"),
    )
    return response


@router.delete("/agents/{agent_id}/mcp-server", status_code=204)
async def delete_agent_mcp_server(
    agent_id: str = Path(..., description="The agent ID"),
    current_user: AuthenticatedPrincipal = authorize(AGENT_RESOURCE_ADMIN, detail=_ADMIN_MESSAGE),
) -> None:
    """Remove this agent's MCP exposure. Connected clients get 404 on their next request."""
    agent_db_id = (await _require_exposure_view(agent_id)).agent_id
    if not await delete_agent_mcp_exposure(agent_db_id):
        raise ApiError(404, ErrorCode.MCP_EXPOSURE_NOT_FOUND, "MCP server exposure not found")
    await record_audit_event(
        tenant_name=current_user.tenant_name,
        actor_user_id=current_user.user_id,
        actor_principal_kind=current_user.principal_kind,
        action="agent.mcp_server.delete",
        resource_type="agent",
        resource_id=agent_db_id,
        before=None,
        after=None,
    )


class AgentMcpConnectedAppResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    resource_kind: Literal["agent", "inbox"] = "agent"
    agent_id: str | None
    agent_name: str
    client_id: str
    client_name: str | None
    scope: str
    created_at: datetime
    last_used_at: datetime


def _connection_owner(current_user: AuthenticatedPrincipal) -> GrantOwner:
    require_user_principal(current_user, detail="A signed-in user is required")
    issuer = agent_mcp_login_issuer(settings)
    if current_user.is_runtime_session or not issuer or current_user.identity.issuer != normalize_issuer(issuer):
        raise ApiError(403, ErrorCode.MCP_CONNECTION_DENIED, "This sign-in cannot manage MCP connections")
    # OAuth grants store the verified upstream subject, while REST uses canonical provider-qualified identities.
    return GrantOwner(
        user_id=current_user.identity.subject,
        login_issuer=current_user.identity.issuer,
        include_unrecorded=accepts_unrecorded_login_issuer(settings),
    )


@router.get(
    "/agent-mcp-connections", response_model=list[AgentMcpConnectedAppResponse], response_model_exclude_defaults=True
)
async def get_my_mcp_connections(
    response: Response,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    limit: Annotated[int, Query(ge=1, le=100)] = 50,
    offset: Annotated[int, Query(ge=0, deprecated=True, description=DEPRECATED_OFFSET)] = 0,
    cursor: Annotated[str | None, Query(min_length=1, max_length=2048)] = None,
) -> list[AgentMcpConnectedAppResponse]:
    """The signed-in user's external MCP clients, across agent exposures and the enabled inbox, newest first.

    Agent connections keep their original shape (resource_kind defaults to agent). Inbox connections return
    resource_kind inbox, a null agent_id and the inbox display name.

    The list body is the historical contract; the next page's cursor is the ``X-Next-Cursor`` response header.
    """
    skip = legacy_offset(offset, cursor)
    owner = _connection_owner(current_user)
    context = listing_context(listing="agent_mcp_connections", tenant=current_user.tenant_name, caller=owner.user_id)
    after = None
    if cursor is not None:
        try:
            created_at, grant_id = decode_timestamp_cursor(cursor, context=context, field="created_at")
        except ValueError as exc:
            raise ApiError(400, ErrorCode.INVALID_LISTING_CURSOR, "Invalid or mismatched cursor.") from exc
        after = (created_at.replace(tzinfo=timezone.utc), grant_id)
    apps = await list_user_connected_apps(owner=owner, limit=limit + 1, after=after, legacy_offset=skip)
    page = apps[:limit]
    if len(apps) > limit:
        response.headers["X-Next-Cursor"] = encode_timestamp_cursor(
            page[-1].created_at, page[-1].id, context=context, field="created_at"
        )
    return [AgentMcpConnectedAppResponse.model_validate(app, from_attributes=True) for app in page]


@router.delete("/agent-mcp-connections/{grant_id}", status_code=204)
async def delete_my_mcp_connection(
    grant_id: Annotated[UUID, Path()],
    current_user: Annotated[AuthenticatedPrincipal, authorize(HUMAN_USER, detail="A signed-in user is required")],
) -> None:
    """Revoke a connection belonging to the signed-in user, including its upstream session."""
    owner = _connection_owner(current_user)
    revoked = await revoke_user_connected_app(grant_id=str(grant_id), owner=owner)
    if revoked is None:
        raise ApiError(404, ErrorCode.MCP_CONNECTION_NOT_FOUND, "MCP connection not found")
    await end_upstream_session(revoked)
