"""Read-only setup probe for remote Streamable HTTP servers."""

import asyncio
import re
from typing import Annotated, Literal
from urllib.parse import urlsplit

from fastapi import APIRouter, status
from pydantic import BaseModel, ConfigDict, field_validator

from agentflow_core.app.api_errors import ApiError, api_error_responses
from agentflow_core.app.authorization import authorize, resource_writer
from agentflow_core.app.endpoints.mcp_server_contracts import _MCP_ADMIN_MACHINE_SCOPES, _MCP_ADMIN_MESSAGE
from agentflow_core.error_codes import ErrorCode
from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.mcp.client import StreamableHttpMcpClient
from agentflow_core.mcp.errors import McpClientError
from agentflow_core.mcp_contract import validate_streamable_http_endpoint
from agentflow_core.security.redaction import redact_text

router = APIRouter(tags=["mcp-servers"])


class McpProbeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    endpoint_url: str

    @field_validator("endpoint_url")
    @classmethod
    def validate_endpoint(cls, value: str) -> str:
        return validate_streamable_http_endpoint(value)


class McpProbeResult(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str
    display_name: str
    auth_type: Literal["none", "oauth", "static_headers"]


@router.post("/mcp-servers/probe", response_model=McpProbeResult, responses=api_error_responses(403, 422, 504))
async def probe_mcp_server(
    body: McpProbeRequest,
    current_user: Annotated[
        AuthenticatedPrincipal,
        authorize(resource_writer("tools:write", *_MCP_ADMIN_MACHINE_SCOPES), detail=_MCP_ADMIN_MESSAGE),
    ],
) -> McpProbeResult:
    host = urlsplit(body.endpoint_url).hostname
    assert host is not None  # URL validation requires an HTTPS public host.
    name = "mcp_" + re.sub(r"[^a-z0-9_]", "_", host.lower())[:59]
    try:
        async with asyncio.timeout(10):
            discovery = await StreamableHttpMcpClient(timeout_seconds=10, read_timeout_seconds=10).discover(
                body.endpoint_url
            )
    except TimeoutError as exc:
        raise ApiError(
            status.HTTP_504_GATEWAY_TIMEOUT, ErrorCode.MCP_PROBE_TIMEOUT, "The MCP setup probe timed out."
        ) from exc
    except McpClientError as exc:
        if exc.status_code == 401:
            return McpProbeResult(
                name=name,
                display_name=host,
                auth_type="oauth" if exc.resource_metadata_url is not None else "static_headers",
            )
        raise ApiError(
            status.HTTP_422_UNPROCESSABLE_CONTENT, ErrorCode.MCP_PROBE_FAILED, redact_text(str(exc))
        ) from exc
    return McpProbeResult(
        name=name, display_name=discovery.server_name if discovery.server_name is not None else host, auth_type="none"
    )
