"""The setup probe crosses the real MCP SDK/HTTP boundary without persisting a server."""

import json

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import httpx2
from mcp_types import SERVER_INFO_META_KEY
import pytest
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from app.api_errors import ApiError, api_error_handler
from app.endpoints.mcp_onboarding import router
from app.middleware.auth0_middleware import get_current_user
from framework.mcp import client as mcp_client
from tests.fixtures.principals import authenticated_principal_fixture


@pytest.mark.parametrize("auth", ["none", "oauth", "static_headers", "unstamped", "malformed_stamp"])
async def test_probe_detects_auth_through_sdk_and_requires_admin(monkeypatch, auth):
    requests = []

    async def provider(scope, receive, send):
        request = Request(scope, receive)
        requests.append(request.method)
        if auth in {"oauth", "static_headers"}:
            headers = (
                {
                    "WWW-Authenticate": (
                        'Bearer resource_metadata="https://provider.example.com/.well-known/oauth-protected-resource"'
                    )
                }
                if auth == "oauth"
                else {"WWW-Authenticate": 'Bearer realm="api"'}
            )
            response = Response(status_code=401, headers=headers)
        elif request.method != "POST":
            response = Response(status_code=405)
        else:
            payload = json.loads(await request.body())
            if payload.get("method") == "server/discover" and auth in {"unstamped", "malformed_stamp"}:
                body = {
                    "supportedVersions": ["2026-07-28"],
                    "capabilities": {"tools": {}},
                    "ttlMs": 1000,
                    "cacheScope": "private",
                    "resultType": "complete",
                }
                if auth == "malformed_stamp":
                    body["_meta"] = {SERVER_INFO_META_KEY: {"name": 123}}
                response = JSONResponse({"jsonrpc": "2.0", "id": payload["id"], "result": body})
                await response(scope, receive, send)
                return
            if payload.get("method") == "server/discover":
                response = JSONResponse(
                    {"jsonrpc": "2.0", "id": payload["id"], "error": {"code": -32601, "message": "Method not found"}}
                )
                await response(scope, receive, send)
                return
            if "id" not in payload:
                response = Response(status_code=202)
            else:
                result = (
                    {
                        "protocolVersion": "2025-11-25",
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": "Example Docs", "version": "1"},
                    }
                    if payload["method"] == "initialize"
                    else {"tools": [], "ttlMs": 1000, "cacheScope": "private", "resultType": "complete"}
                )
                response = JSONResponse({"jsonrpc": "2.0", "id": payload["id"], "result": result})
        await response(scope, receive, send)

    async def public_host(url):
        return url

    def http_client(*, headers, timeout: httpx2.Timeout):
        return httpx2.AsyncClient(
            transport=httpx2.ASGITransport(app=provider), headers=headers, timeout=timeout, follow_redirects=False
        )

    monkeypatch.setattr(mcp_client, "assert_url_fetch_allowed", public_host)
    monkeypatch.setattr(mcp_client, "_create_mcp_http_client", http_client)
    principal = authenticated_principal_fixture(
        user_id="mcp-probe-admin", tenant_name="test", token_scopes=["agentflow:admin"]
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: principal
    async with AsyncClient(transport=ASGITransport(app=app), base_url="https://agentflow.example.com") as client:
        result = await client.post(
            "/api/v1/mcp-servers/probe", json={"endpoint_url": "https://provider.example.com/mcp"}
        )
        assert result.status_code == 200, result.text
        assert result.json() == {
            "name": "mcp_provider_example_com",
            "display_name": "Example Docs" if auth == "none" else "provider.example.com",
            "auth_type": "none" if auth in {"unstamped", "malformed_stamp"} else auth,
        }
        count = len(requests)
        principal = authenticated_principal_fixture(user_id="mcp-probe-member", tenant_name="test")
        forbidden = await client.post(
            "/api/v1/mcp-servers/probe", json={"endpoint_url": "https://provider.example.com/mcp"}
        )
        assert forbidden.status_code == 403
        assert len(requests) == count
        # The admin policy runs before body validation, so the invalid-URL check needs an admin caller again.
        principal = authenticated_principal_fixture(
            user_id="mcp-probe-admin", tenant_name="test", token_scopes=["agentflow:admin"]
        )
        invalid = await client.post("/api/v1/mcp-servers/probe", json={"endpoint_url": "http://localhost/mcp"})
        assert invalid.status_code == 422
        assert len(requests) == count
