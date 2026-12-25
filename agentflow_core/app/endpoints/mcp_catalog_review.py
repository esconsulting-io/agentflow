"""Administrator review of changed, assigned MCP definitions."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import authorize, resource_writer
from agentflow_core.app.endpoints.mcp_server_contracts import _require_mcp_admin
from agentflow_core.app.endpoints.mcp_server_provisioning import _invalidate_mcp_catalog_caches
from agentflow_core.app.middleware.auth import get_current_user
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.mcp.notifications import McpServiceError
from agentflow_core.mcp.service import McpService

router = APIRouter(tags=["mcp-servers"])
CurrentUser = Annotated[AuthenticatedPrincipal, Depends(get_current_user)]


class CatalogReview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tool_id: UUID
    name: str
    approved: dict[str, JsonValue]
    proposed: dict[str, JsonValue] | None


class CatalogApproval(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_digest: str = Field(pattern=r"^[0-9a-f]{64}$", strict=True)


# Pending reviews of one server's imported tools: bounded by the server's tool catalog.
CATALOG_REVIEW_LIST_LIMIT = 500


@router.get(
    "/mcp-servers/{server_id}/catalog-reviews",
    response_model=list[CatalogReview],
    responses=api_error_responses(403, 404),
)
async def list_reviews(
    server_id: UUID,
    current_user: CurrentUser,
    limit: Annotated[
        int, Query(ge=1, le=CATALOG_REVIEW_LIST_LIMIT, description="Most pending reviews to return")
    ] = CATALOG_REVIEW_LIST_LIMIT,
) -> list[CatalogReview]:
    await _require_mcp_admin(current_user)
    try:
        # Reviews are derived from the server's stored catalog (one per changed imported tool), not a table.
        reviews = await McpService.list_catalog_reviews(str(server_id))
        return [CatalogReview.model_validate(item) for item in reviews[:limit]]
    except McpServiceError as exc:
        raise ApiError(404, ErrorCode.MCP_SERVER_NOT_FOUND, str(exc)) from exc


@router.post(
    "/mcp-servers/{server_id}/catalog-reviews/{tool_id}/approve",
    status_code=204,
    responses=api_error_responses(403, 409),
    dependencies=[
        authorize(
            resource_writer("tools:write", "tools:admin", "tools:*"),
            detail="Tenant admin permission required for MCP server changes.",
        )
    ],
)
async def approve_review(server_id: UUID, tool_id: UUID, body: CatalogApproval, current_user: CurrentUser) -> Response:
    try:
        await McpService.approve_catalog_tool(
            str(server_id), str(tool_id), expected_digest=body.expected_digest, audit_principal=current_user
        )
    except McpServiceError as exc:
        raise ApiError(409, ErrorCode.MCP_CATALOG_REVIEW_CONFLICT, str(exc)) from exc
    await _invalidate_mcp_catalog_caches(str(server_id))
    return Response(status_code=204)
