"""Owner/admin add-to-agent actions for installed MCP servers and bundled Connections providers."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Path
from pydantic import BaseModel, ConfigDict, Field

from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.authorization import RESOURCE_ACCESS, authorize
from agentflow_core.app.endpoints.agent_assignment_routes import AgentIdPath
from agentflow_core.app.endpoints.mcp_server_contracts import _load_server
from agentflow_core.app.endpoints.mcp_server_provisioning import (
    _discover,
    _import_mcp_discovery,
    _stored_catalog_discovery,
)
from agentflow_core.app.endpoints.principal_guards import is_tenant_admin_principal
from agentflow_core.app.endpoints.shared import invalidate_agent_resource_runtime_cache
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.database.admin_audit_store import record_audit_event_in_session
from agentflow_core.database.connection import get_async_session
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.integrations.action_completion import (
    IntegrationActionConflict,
    IntegrationActionNotFound,
    complete_integration_action_in_session,
    validate_integration_action_in_session,
)
from agentflow_core.integrations.states import resolve_integration_states
from agentflow_core.mcp.errors import McpClientError, McpTokenRefreshError
from agentflow_core.mcp.notifications import McpServiceError
from agentflow_core.mcp.server_assignment import assign_integration_to_agent, require_agent_mcp_manager
from agentflow_core.mcp.service import McpService
from agentflow_core.mcp_contract import McpServerRecord, credential_scope_for_auth_type
from agentflow_core.provider_catalog.directory import get_integration_directory
from agentflow_core.provider_catalog.integrations import CONNECTION_PROVIDERS
from agentflow_core.security.redaction import redact_text

router = APIRouter(tags=["integrations"])


class IntegrationAddRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    integration_action_id: str | None = Field(
        default=None, pattern=r"^ia_[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
    )


class IntegrationAddResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    agent_id: str
    entry_id: str
    assigned_tool_names: list[str]
    server_id: str | None
    completion_status: str | None = None


@router.post(
    "/agents/{agent_id}/integrations/{entry_id}:add",
    response_model=IntegrationAddResponse,
    dependencies=[authorize(RESOURCE_ACCESS)],
)
async def add_integration_to_agent(
    agent_id: AgentIdPath,
    entry_id: Annotated[str, Path(min_length=3, max_length=200)],
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    body: Annotated[IntegrationAddRequest | None, Body()] = None,
) -> IntegrationAddResponse:
    if current_user.is_runtime_session:
        raise ApiError(403, ErrorCode.RUNTIME_ASSIGNMENT_DENIED, "Runtime sessions cannot change agent integrations")
    is_admin = await is_tenant_admin_principal(current_user, detail="Agent owner or tenant admin permission required")
    try:
        async with get_async_session() as session:
            await require_agent_mcp_manager(
                agent_id, actor_user_id=current_user.user_id, is_admin=is_admin, session=session
            )
            entry = next(
                (
                    entry
                    for entry in await get_integration_directory(session, include_installed_alternatives=True)
                    if entry.entry_id == entry_id
                ),
                None,
            )
        if entry is None:
            raise ApiError(404, ErrorCode.INTEGRATION_NOT_FOUND, "Integration was not found")
        server_id = entry.server_id
        names = None
        if entry.family == "mcp":
            if server_id is None:
                raise ApiError(
                    409, ErrorCode.INTEGRATION_NOT_INSTALLED, "Ask a workspace admin to install this integration first"
                )
            server = await _load_server(UUID(server_id))
            await _prepare_server_catalog(server, current_user, is_admin=is_admin)

        else:
            if entry.provider_id is None:
                raise McpServiceError("Connection directory entry has no provider")
            provider = CONNECTION_PROVIDERS[entry.provider_id]
            names = tuple(binding.tool_name for binding in provider.tool_bindings)
        completion_status = None
        async with get_async_session() as session, session.begin():
            if body is not None and body.integration_action_id is not None:
                await validate_integration_action_in_session(
                    session,
                    request_id=body.integration_action_id,
                    entry_id=entry_id,
                    principal=current_user,
                    expected_agent_id=agent_id,
                )
            assigned = await assign_integration_to_agent(
                agent_id=agent_id,
                actor_user_id=current_user.user_id,
                is_admin=is_admin,
                server_id=server_id,
                tool_names=names,
                session=session,
            )
            await record_audit_event_in_session(
                session,
                tenant_name=current_user.tenant_name,
                actor_user_id=current_user.user_id,
                actor_principal_kind=current_user.principal_kind,
                action="agent.integration.add",
                resource_type="agent",
                resource_id=agent_id,
                before=None,
                after={"entry_id": entry_id, "server_id": server_id, "assigned_tool_names": assigned},
            )
            if body is not None and body.integration_action_id is not None:
                [state] = await resolve_integration_states(
                    session, principal=current_user, agent_id=agent_id, entry_ids=[entry_id]
                )
                completion_status = state.state
                if state.state == "ready":
                    completion = await complete_integration_action_in_session(
                        session,
                        request_id=body.integration_action_id,
                        entry_id=entry_id,
                        principal=current_user,
                        expected_agent_id=agent_id,
                    )
                    completion_status = completion.status
    except IntegrationActionNotFound as exc:
        raise ApiError(404, ErrorCode.INTEGRATION_ACTION_NOT_FOUND, str(exc)) from exc
    except IntegrationActionConflict as exc:
        raise ApiError(409, ErrorCode.INTEGRATION_ACTION_CONFLICT, str(exc)) from exc
    except PermissionError as exc:
        raise ApiError(403, ErrorCode.INTEGRATION_ASSIGNMENT_DENIED, str(exc)) from exc
    except McpServiceError as exc:
        raise ApiError(422, ErrorCode.INTEGRATION_ASSIGNMENT_INVALID, str(exc)) from exc
    except (McpClientError, McpTokenRefreshError) as exc:
        raise ApiError(422, ErrorCode.INTEGRATION_DISCOVERY_FAILED, redact_text(str(exc))) from exc
    await invalidate_agent_resource_runtime_cache(agent_id, tools=True, operation="integration assignment")
    return IntegrationAddResponse(
        agent_id=agent_id,
        entry_id=entry_id,
        server_id=server_id,
        assigned_tool_names=assigned,
        completion_status=completion_status,
    )


async def _prepare_server_catalog(
    server: McpServerRecord, principal: AuthenticatedPrincipal, *, is_admin: bool
) -> None:
    if server.auth_type == "oauth":
        credential = await McpService.get_runtime_credential(
            server_id=server.id, credential_scope="user", user_id=principal.user_id
        )
        should_discover = credential is not None and credential.status == "active"
    else:
        should_discover = is_admin
    if should_discover:
        await _discover(
            server=server, credential_scope=credential_scope_for_auth_type(server.auth_type), current_user=principal
        )
    elif _stored_catalog_discovery(server) is None and server.auth_type == "oauth":
        return
    elif _stored_catalog_discovery(server) is None:
        message = (
            "Connect your account and discover this server first"
            if server.auth_type == "oauth"
            else "Ask a workspace admin to discover this server first"
        )
        raise ApiError(409, ErrorCode.INTEGRATION_DISCOVERY_REQUIRED, message)
    await _import_mcp_discovery(server=server, actor_user_id=principal.user_id)


@router.post(
    "/agents/{agent_id}/mcp-servers/{server_id}:add",
    response_model=IntegrationAddResponse,
    dependencies=[authorize(RESOURCE_ACCESS)],
)
async def add_installed_mcp_server_to_agent(
    agent_id: AgentIdPath,
    server_id: UUID,
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
) -> IntegrationAddResponse:
    if current_user.is_runtime_session:
        raise ApiError(403, ErrorCode.RUNTIME_ASSIGNMENT_DENIED, "Runtime sessions cannot change agent integrations")
    is_admin = await is_tenant_admin_principal(current_user, detail="Agent owner or tenant admin permission required")
    try:
        async with get_async_session() as session:
            await require_agent_mcp_manager(
                agent_id, actor_user_id=current_user.user_id, is_admin=is_admin, session=session
            )
        server = await _load_server(server_id)
        await _prepare_server_catalog(server, current_user, is_admin=is_admin)
        async with get_async_session() as session, session.begin():
            names = await assign_integration_to_agent(
                agent_id=agent_id,
                server_id=str(server_id),
                actor_user_id=current_user.user_id,
                is_admin=is_admin,
                session=session,
            )
            await record_audit_event_in_session(
                session,
                tenant_name=current_user.tenant_name,
                actor_user_id=current_user.user_id,
                actor_principal_kind=current_user.principal_kind,
                action="agent.integration.add",
                resource_type="agent",
                resource_id=agent_id,
                before=None,
                after={"server_id": str(server_id), "assigned_tool_names": names},
            )
    except PermissionError as exc:
        raise ApiError(403, ErrorCode.INTEGRATION_ASSIGNMENT_DENIED, str(exc)) from exc
    except McpServiceError as exc:
        raise ApiError(422, ErrorCode.INTEGRATION_ASSIGNMENT_INVALID, str(exc)) from exc
    except (McpClientError, McpTokenRefreshError) as exc:
        raise ApiError(422, ErrorCode.INTEGRATION_DISCOVERY_FAILED, redact_text(str(exc))) from exc
    await invalidate_agent_resource_runtime_cache(agent_id, tools=True, operation="integration assignment")
    return IntegrationAddResponse(
        agent_id=agent_id, entry_id=f"mcp:{server_id}", server_id=str(server_id), assigned_tool_names=names
    )
