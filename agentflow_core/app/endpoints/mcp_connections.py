"""The signed-in member's MCP accounts; administrative configuration stays private."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, status
from pydantic import BaseModel, ConfigDict

from agentflow_core.agents.mcp_user_connections import list_user_connections
from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.error_codes import ErrorCode
from agentflow_core.execution.scoped_runtime import runtime_resource_is_enabled
from agentflow_core.identity.principal import AuthenticatedPrincipal

router = APIRouter(tags=["mcp-connections"])


class McpConnection(BaseModel):
    model_config = ConfigDict(extra="forbid")

    server_id: str
    display_name: str
    credential_id: str | None
    status: Literal["active", "disabled", "needs_reauth", "not_connected", "connecting"]


# One entry per OAuth MCP server the member can connect: bounded by the tenant's MCP servers.
MCP_CONNECTION_LIST_LIMIT = 200


@router.get("/mcp-connections", response_model=list[McpConnection], responses=api_error_responses(403))
async def list_mcp_connections(
    current_user: Annotated[AuthenticatedPrincipal, Depends(get_current_user)],
    limit: Annotated[
        int, Query(ge=1, le=MCP_CONNECTION_LIST_LIMIT, description="Most connections to return, by display name")
    ] = MCP_CONNECTION_LIST_LIMIT,
) -> list[McpConnection]:
    if current_user.principal_kind != "human" or current_user.is_runtime_session:
        raise ApiError(
            status.HTTP_403_FORBIDDEN, ErrorCode.USER_PRINCIPAL_REQUIRED, "MCP accounts require a user principal."
        )
    connections = await list_user_connections(current_user)
    # The runtime scope filter runs in code after the read, so the cap applies to the enabled connections.
    return [
        McpConnection(
            server_id=connection.server_id,
            display_name=connection.display_name,
            credential_id=connection.credential_id,
            status=connection.status,
        )
        for connection in connections
        if runtime_resource_is_enabled(
            current_user,
            resource_type="mcp_server",
            resource_id=connection.server_id,
            resource_name=connection.server_name,
        )
    ][:limit]
