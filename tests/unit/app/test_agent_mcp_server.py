"""Agent-as-MCP-server resource server: discovery, bearer checks, exposure and grant gating, principal, dispatch."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime
import json
from types import SimpleNamespace
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.security import HTTPAuthorizationCredentials
import httpx
import jwt
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from pydantic import SecretStr
import pytest
from starlette.requests import Request

from agentflow_core.agent_mcp.contract import default_server_name
from agentflow_core.agent_mcp.exposure_service import AgentMcpExposure, validate_enabled_tools
from agentflow_core.agent_mcp.tokens import agent_mcp_token_secret, mint_access_token
from agentflow_core.app.endpoints import agent_mcp_exposure
from agentflow_core.app.mcp_server import routes, tools
from agentflow_core.app.mcp_server.context import AgentMcpRequestContext
from agentflow_core.app.mcp_server.server import agent_mcp_server
from agentflow_core.app.middleware.auth import (
    dependencies as auth_dependencies,
    principals as auth_principals,
    tenant as auth_tenant,
)
import agentflow_core.config.settings as config_settings
from agentflow_core.models.executable import EventType

BASE_URL = "https://api.agentflow.test"
AUTH0_ISSUER = "https://login.agentflow.test/"
TENANT = "acme"
AGENT_ID = "agent-1"
PUBLIC_ID = "agx_" + "A" * 22
OTHER_PUBLIC_ID = "agx_" + "B" * 22
GRANT_ID = "6f1c9a52-3d0e-4b8e-9f43-0d1f6f0d8e11"
USER_ID = "auth0|user-1"
RESOURCE = f"{BASE_URL}/mcp/x/{PUBLIC_ID}"
PATH = f"/mcp/x/{PUBLIC_ID}"
METADATA_URL = f"{BASE_URL}/.well-known/oauth-protected-resource/mcp/x/{PUBLIC_ID}"
MCP_HEADERS = {
    "Accept": "application/json, text/event-stream",
    "Content-Type": "application/json",
    "MCP-Protocol-Version": "2025-06-18",
}


def _exposure(*, tools_enabled: tuple[str, ...] = ("get_prompt", "list_skills")) -> AgentMcpExposure:
    now = datetime.now(UTC)
    return AgentMcpExposure(
        agent_id=AGENT_ID,
        public_id=PUBLIC_ID,
        enabled=True,
        enabled_tools=validate_enabled_tools(list(tools_enabled)),
        server_name="sales-agent",
        instructions=None,
        created_by_user_id="admin",
        updated_by_user_id="admin",
        created_at=now,
        updated_at=now,
    )


def _grant(*, scope: str = "agentflow:mcp", login_issuer: str | None = None) -> SimpleNamespace:
    """The stored connection behind ``_token()``. By default it records no issuer, like one made before an upgrade."""
    return SimpleNamespace(
        id=GRANT_ID,
        user_id=USER_ID,
        login_issuer=login_issuer,
        client_id="https://claude.ai/oauth/mcp-client.json",
        scope=scope,
    )


def _token(
    *,
    resource: str = RESOURCE,
    public_id: str = PUBLIC_ID,
    scope: str = "agentflow:mcp",
    subject: str = USER_ID,
    tenant: str = TENANT,
    login_issuer: str = AUTH0_ISSUER,
) -> str:
    token, _expires_in = mint_access_token(
        resource=resource,
        subject=subject,
        tenant=tenant,
        public_id=public_id,
        grant_id=GRANT_ID,
        client_id="https://claude.ai/oauth/mcp-client.json",
        scope=scope,
        email="pat@acme.test",
        name="Pat Doe",
        permissions=("read:agents",),
        login_issuer=login_issuer,
    )
    return token


def _token_without_a_login_issuer() -> str:
    """What AgentFlow issued before it recorded the login issuer."""
    token = _token()
    claims = jwt.decode(token, options={"verify_signature": False})
    del claims["mcp_login_issuer"]
    return jwt.encode(claims, agent_mcp_token_secret(), algorithm="HS256", headers={"typ": "at+jwt"})


def _configure_login(monkeypatch: pytest.MonkeyPatch, issuer_setting: str, issuer: str) -> None:
    for name in ("AGENT_MCP_AUTH0_ISSUER", "AGENT_MCP_OIDC_ISSUER"):
        monkeypatch.setattr(routes.settings, name, issuer if name == issuer_setting else None)


def _auth(token: str | None = None) -> dict[str, str]:
    return {**MCP_HEADERS, "Authorization": f"Bearer {token or _token()}"}


class _State:
    def __init__(self) -> None:
        self.active: tuple[AgentMcpExposure, Any] | None = (
            _exposure(),
            _grant(),
        )
        self.grant_lookups: list[tuple[str, str]] = []
        self.agent_error: HTTPException | None = None
        self.loaded_agents: list[str] = []
        self.principals: list[Any] = []


@pytest.fixture
def mcp_client(monkeypatch: pytest.MonkeyPatch) -> tuple[Any, _State]:
    state = _State()
    monkeypatch.setattr(routes.settings, "AGENT_MCP_PUBLIC_BASE_URL", BASE_URL)
    monkeypatch.setattr(routes.settings, "AGENT_MCP_TOKEN_SECRET", SecretStr("s" * 48))
    monkeypatch.setattr(routes.settings, "AGENT_MCP_AUTH0_ISSUER", AUTH0_ISSUER)
    monkeypatch.setattr(routes.settings, "AGENT_MCP_ALLOWED_ORIGINS", "https://claude.ai")
    # Real principal construction; only tenant DB binding and its DB-backed enrichments are stubbed.
    monkeypatch.setattr(auth_tenant, "set_current_tenant", lambda _name: None)

    async def no_service_tier() -> None:
        return None

    async def same_budget_context(*, principal, context):
        return context

    monkeypatch.setattr(auth_tenant, "get_tenant_service_tier", no_service_tier)
    monkeypatch.setattr(auth_principals, "attach_budget_guardrail_identity", same_budget_context)

    async def fake_grant_lookup(*, public_id: str, grant_id: str):
        state.grant_lookups.append((public_id, grant_id))
        return state.active

    async def fake_get_agent(agent_id: str):
        state.loaded_agents.append(agent_id)
        if state.agent_error is not None:
            raise state.agent_error
        return SimpleNamespace(
            _db_agent_id=agent_id,
            name="Sales Agent",
            description="Helps the sales team.",
            resolve_selected_tool_names=lambda _selected: {"load_skill", "retrieval", "read_kb_document"},
        )

    async def fake_admin(principal):
        state.principals.append(principal)
        return False

    async def fake_get_prompt(context: AgentMcpRequestContext, _arguments: dict[str, Any]) -> dict[str, Any]:
        return {
            "agent_id": context.agent_id,
            "agent_name": context.agent.name,
            "system_prompt": "You sell.",
            "blocks": [],
        }

    monkeypatch.setattr(routes, "get_active_grant_for_exposure", fake_grant_lookup)
    monkeypatch.setattr("agentflow_core.app.endpoints.shared.get_agent_by_id", fake_get_agent)
    monkeypatch.setattr("agentflow_core.app.mcp_server.tools.get_agent_by_id", fake_get_agent)
    monkeypatch.setattr("agentflow_core.app.mcp_server.routes.get_agent_by_id", fake_get_agent)
    monkeypatch.setattr("agentflow_core.app.mcp_server.oauth.routes.get_agent_by_id", fake_get_agent)
    monkeypatch.setattr("agentflow_core.app.endpoints.request_context.resolve_request_tool_context_admin", fake_admin)
    monkeypatch.setattr("agentflow_core.app.mcp_server.routes.resolve_request_tool_context_admin", fake_admin)
    monkeypatch.setattr("agentflow_core.app.mcp_server.oauth.routes.resolve_request_tool_context_admin", fake_admin)
    monkeypatch.setattr(
        "agentflow_core.app.endpoints.request_context.set_resolved_request_tool_context", lambda **_kwargs: None
    )
    monkeypatch.setattr(
        "agentflow_core.app.mcp_server.routes.set_resolved_request_tool_context", lambda **_kwargs: None
    )
    monkeypatch.setattr(
        "agentflow_core.app.mcp_server.context.set_resolved_request_tool_context", lambda **_kwargs: None
    )
    monkeypatch.setattr(
        "agentflow_core.app.mcp_server.oauth.routes.set_resolved_request_tool_context", lambda **_kwargs: None
    )
    monkeypatch.setitem(tools.TOOL_HANDLERS, "get_prompt", fake_get_prompt)

    @asynccontextmanager
    async def open_client() -> AsyncIterator[httpx.AsyncClient]:
        manager = StreamableHTTPSessionManager(app=agent_mcp_server, stateless=True)
        monkeypatch.setattr(routes, "agent_mcp_session_manager", manager)
        app = FastAPI()
        app.include_router(routes.router)
        async with manager.run():
            transport = httpx.ASGITransport(app=app)

            async def modern_headers(request: httpx.Request) -> None:
                if request.headers.get("MCP-Protocol-Version") == "2026-07-28":
                    body = json.loads(request.content)
                    request.headers["Mcp-Method"] = body["method"]
                    name = body["params"].get("name")
                    if name is not None:
                        request.headers["Mcp-Name"] = name

            async with httpx.AsyncClient(
                transport=transport, base_url=BASE_URL, event_hooks={"request": [modern_headers]}
            ) as client:
                yield client

    return open_client, state


def _rpc(method: str, params: dict[str, Any] | None = None, request_id: int = 1) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params or {}}


def _versioned_rpc(protocol: str, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    message = _rpc(method, params)
    if protocol == "2026-07-28":
        message["params"]["_meta"] = {
            "io.modelcontextprotocol/protocolVersion": protocol,
            "io.modelcontextprotocol/clientCapabilities": {},
        }
    return message


def _rpc_result(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    if response.headers["content-type"].startswith("application/json"):
        return response.json()
    data_lines = [line[len("data: ") :] for line in response.text.splitlines() if line.startswith("data: ")]
    return json.loads(data_lines[-1])


async def test_protected_resource_metadata_names_agentflow_without_a_lookup(mcp_client):
    open_client, state = mcp_client
    async with open_client() as client:
        response = await client.get(f"/.well-known/oauth-protected-resource/mcp/x/{PUBLIC_ID}")
        assert response.status_code == 200
        assert response.json() == {
            "resource": RESOURCE,
            "authorization_servers": [BASE_URL],
            "scopes_supported": ["agentflow:read", "agentflow:run", "agentflow:mcp", "offline_access"],
            "bearer_methods_supported": ["header"],
            "resource_name": "AgentFlow agent",
        }
        malformed = await client.get("/.well-known/oauth-protected-resource/mcp/x/agx_short")
        assert malformed.status_code == 404
    assert state.grant_lookups == []


async def test_unauthenticated_and_invalid_tokens_get_the_challenge_without_a_lookup(mcp_client):
    open_client, state = mcp_client
    async with open_client() as client:
        missing = await client.post(PATH, json=_rpc("tools/list"), headers=MCP_HEADERS)
        assert missing.status_code == 401
        assert missing.headers["www-authenticate"] == (
            f'Bearer resource_metadata="{METADATA_URL}", scope="agentflow:mcp"'
        )

        forged = await client.post(PATH, json=_rpc("tools/list"), headers=_auth("not-a-jwt"))
        assert forged.status_code == 401
        assert forged.headers["www-authenticate"].startswith('Bearer error="invalid_token"')

        other_server = _token(resource=f"{BASE_URL}/mcp/x/{OTHER_PUBLIC_ID}", public_id=OTHER_PUBLIC_ID)
        replayed = await client.post(PATH, json=_rpc("tools/list"), headers=_auth(other_server))
        assert replayed.status_code == 401
        assert replayed.headers["www-authenticate"].startswith('Bearer error="invalid_token"')

        no_scope = await client.post(PATH, json=_rpc("tools/list"), headers=_auth(_token(scope="offline_access")))
        assert no_scope.status_code == 403
        assert no_scope.headers["www-authenticate"].startswith('Bearer error="insufficient_scope"')
    assert state.grant_lookups == []


async def test_browser_origins_must_be_allowlisted(mcp_client):
    open_client, _state = mcp_client
    async with open_client() as client:
        evil = await client.post(PATH, json=_rpc("tools/list"), headers={**_auth(), "Origin": "https://evil.test"})
        assert evil.status_code == 403
        allowed = await client.post(PATH, json=_rpc("tools/list"), headers={**_auth(), "Origin": "https://claude.ai"})
        assert allowed.status_code == 200


async def test_inactive_grants_force_reauthorization_and_inaccessible_agents_are_not_found(mcp_client):
    open_client, state = mcp_client
    async with open_client() as client:
        # Revoked grant or disabled exposure: 401 + challenge, the only status that makes MCP clients re-authorize.
        state.active = None
        revoked = await client.post(PATH, json=_rpc("tools/list"), headers=_auth())
        assert revoked.status_code == 401
        assert 'error="invalid_token"' in revoked.headers["www-authenticate"]
        assert "resource_metadata=" in revoked.headers["www-authenticate"]
        assert state.grant_lookups == [(PUBLIC_ID, GRANT_ID)]
        assert state.loaded_agents == []

        state.active = (_exposure(), SimpleNamespace(user_id="auth0|someone-else"))
        assert (await client.post(PATH, json=_rpc("tools/list"), headers=_auth())).status_code == 401

        state.active = (
            _exposure(),
            _grant(),
        )
        state.agent_error = HTTPException(status_code=403, detail="Tenant admin permission required for this agent.")
        assert (await client.post(PATH, json=_rpc("tools/list"), headers=_auth())).status_code == 404
        assert state.loaded_agents == [AGENT_ID]


async def test_a_chat_only_member_cannot_use_an_exposed_agent_over_mcp(mcp_client, monkeypatch: pytest.MonkeyPatch):
    """Fails if this route, which has no route authentication dependency, skips the chat-only limit."""
    open_client, state = mcp_client
    monkeypatch.setattr(routes.settings, "AGENTFLOW_CHAT_ONLY_MEMBER_TENANTS", frozenset({TENANT}))
    async with open_client() as client:
        refused = await client.post(PATH, json=_rpc("tools/list"), headers=_auth())
    assert refused.status_code == 401
    assert state.loaded_agents == []


@pytest.mark.parametrize(
    ("issuer_setting", "login_issuer", "provider"),
    [
        ("AGENT_MCP_AUTH0_ISSUER", AUTH0_ISSUER, "auth0"),
        ("AGENT_MCP_OIDC_ISSUER", "https://idp.example.test/realms/acme", "keycloak"),
        ("AGENT_MCP_OIDC_ISSUER", "https://idp.example.test/realms/acme/", "keycloak"),
        ("AGENT_MCP_OIDC_ISSUER", "https://backend.example.test", "jwt"),
    ],
)
async def test_the_principal_is_the_users_login_identity_and_never_carries_the_mcp_token(
    mcp_client, monkeypatch, issuer_setting, login_issuer, provider
):
    open_client, state = mcp_client
    if provider == "jwt":
        # The issuer of AGENTFLOW_AUTH_STATIC_* tokens, which is in no trust list.
        monkeypatch.setattr(routes.settings, "AGENTFLOW_AUTH_STATIC_ISSUER", login_issuer)
        monkeypatch.setattr(routes.settings, "AGENTFLOW_AUTH_STATIC_AUDIENCES", '["agentflow-api"]')
        monkeypatch.setattr(routes.settings, "AGENTFLOW_AUTH_STATIC_ALGORITHM", "HS256")
        monkeypatch.setattr(routes.settings, "AGENTFLOW_AUTH_STATIC_SECRET", SecretStr("k" * 32))
    elif issuer_setting == "AGENT_MCP_OIDC_ISSUER":
        trusted = [{"issuer": login_issuer, "audiences": ["agentflow-api"], "provider": provider}]
        monkeypatch.setattr(routes.settings, "AGENTFLOW_AUTH_USER_TRUSTED_ISSUERS", json.dumps(trusted))
    _configure_login(monkeypatch, issuer_setting, login_issuer)
    headers = _auth(_token(login_issuer=login_issuer))
    async with open_client() as client:
        assert (await client.post(PATH, json=_rpc("tools/list"), headers=headers)).status_code == 200
    (principal,) = state.principals
    assert principal.raw_token is None
    assert principal.tenant_name == TENANT
    assert (principal.identity.provider, principal.identity.issuer, principal.identity.subject) == (
        provider,
        login_issuer.rstrip("/"),
        USER_ID,
    )
    assert (principal.email, principal.name, principal.token_scopes) == ("pat@acme.test", "Pat Doe", ("read:agents",))


async def _status_and_challenge(open_client, token: str) -> tuple[int, str | None]:
    async with open_client() as client:
        response = await client.post(PATH, json=_rpc("tools/list"), headers=_auth(token))
    return response.status_code, response.headers.get("www-authenticate")


@pytest.mark.protected_behavior("agent-mcp-token-belongs-to-the-configured-login")
@pytest.mark.parametrize("issuer_setting", ["AGENT_MCP_AUTH0_ISSUER", "AGENT_MCP_OIDC_ISSUER"])
@pytest.mark.parametrize(
    ("token_issuer", "accepted"),
    [
        ("https://idp.example.test/acme/", True),
        ("https://idp.example.test/acme", True),
        ("https://old-idp.example.test/acme/", False),
        ("", False),
    ],
)
async def test_a_token_is_accepted_only_while_its_login_issuer_is_the_configured_one(
    mcp_client, monkeypatch, issuer_setting, token_issuer, accepted
):
    open_client, state = mcp_client
    _configure_login(monkeypatch, issuer_setting, "https://idp.example.test/acme/")

    status_code, challenge = await _status_and_challenge(open_client, _token(login_issuer=token_issuer))

    if accepted:
        assert (status_code, len(state.principals)) == (200, 1)
    else:
        assert status_code == 401
        assert challenge is not None and challenge.startswith('Bearer error="invalid_token"')
        assert METADATA_URL in challenge
        assert (state.grant_lookups, state.principals) == ([], [])


@pytest.mark.protected_behavior("agent-mcp-token-without-a-login-issuer-needs-the-deprecated-login")
@pytest.mark.parametrize(
    ("issuer_setting", "expected_status", "grant_lookups"),
    [("AGENT_MCP_AUTH0_ISSUER", 200, 1), ("AGENT_MCP_OIDC_ISSUER", 401, 0)],
)
async def test_a_token_that_records_no_login_issuer_is_accepted_only_under_the_deprecated_settings(
    mcp_client, monkeypatch, issuer_setting, expected_status, grant_lookups
):
    open_client, state = mcp_client
    _configure_login(monkeypatch, issuer_setting, AUTH0_ISSUER)

    status_code, challenge = await _status_and_challenge(open_client, _token_without_a_login_issuer())

    assert (status_code, len(state.grant_lookups), len(state.principals)) == (
        expected_status,
        grant_lookups,
        grant_lookups,
    )
    if expected_status == 401:
        assert challenge is not None and challenge.startswith('Bearer error="invalid_token"')


@pytest.mark.protected_behavior("agent-mcp-use-needs-the-connections-own-issuer")
@pytest.mark.parametrize("issuer_setting", ["AGENT_MCP_AUTH0_ISSUER", "AGENT_MCP_OIDC_ISSUER"])
@pytest.mark.parametrize(
    ("grant_issuer", "expected_status"),
    [("https://idp.example.test/acme", 200), ("https://old-idp.example.test/acme", 401)],
)
async def test_a_connection_is_used_only_while_its_own_issuer_is_configured(
    mcp_client, monkeypatch, issuer_setting, grant_issuer, expected_status
):
    """The token names the configured issuer, so only the connection itself shows whose user it belongs to."""
    open_client, state = mcp_client
    configured = "https://idp.example.test/acme/"
    _configure_login(monkeypatch, issuer_setting, configured)
    state.active = (_exposure(), _grant(login_issuer=grant_issuer))

    status_code, challenge = await _status_and_challenge(open_client, _token(login_issuer=configured))

    assert (status_code, len(state.principals)) == (expected_status, 1 if expected_status == 200 else 0)
    if expected_status == 401:
        assert challenge is not None and challenge.startswith('Bearer error="invalid_token"')


@pytest.mark.parametrize("protocol", ["2025-11-25", "2026-07-28"])
async def test_initialize_lists_enabled_tools_and_dispatches_calls(mcp_client, protocol):
    open_client, state = mcp_client
    exposure, grant = state.active
    state.active = (
        replace(exposure, enabled_tools=("get_prompt", "list_skills", "ask_agent")),
        _grant(scope="agentflow:read"),
    )
    async with open_client() as client:
        headers = {**_auth(_token(scope="agentflow:read")), "MCP-Protocol-Version": protocol}
        if protocol == "2025-11-25":
            initialized = _rpc_result(
                await client.post(
                    PATH,
                    json=_versioned_rpc(
                        protocol,
                        "initialize",
                        {
                            "protocolVersion": protocol,
                            "capabilities": {},
                            "clientInfo": {"name": "claude-code", "version": "2.0.0"},
                        },
                    ),
                    headers=headers,
                )
            )
            assert initialized["result"]["serverInfo"]["name"] == "sales-agent"
            assert initialized["result"]["instructions"] == "Helps the sales team."
        else:
            discovered = _rpc_result(
                await client.post(PATH, json=_versioned_rpc(protocol, "server/discover"), headers=headers)
            )["result"]
            assert discovered["instructions"] == "Helps the sales team."
            assert discovered["_meta"]["io.modelcontextprotocol/serverInfo"]["name"] == "sales-agent"

        listed = _rpc_result(await client.post(PATH, json=_versioned_rpc(protocol, "tools/list"), headers=headers))
        assert [tool["name"] for tool in listed["result"]["tools"]] == ["get_prompt", "list_skills"]

        forbidden = await client.post(
            PATH,
            json=_versioned_rpc(protocol, "tools/call", {"name": "ask_agent", "arguments": {"message": "Run"}}),
            headers=headers,
        )
        assert forbidden.status_code == 403
        assert forbidden.json()["error"] == "insufficient_scope"

        disabled = _rpc_result(
            await client.post(
                PATH,
                json=_versioned_rpc(protocol, "tools/call", {"name": "get_skill", "arguments": {"name": "x"}}),
                headers=headers,
            )
        )
        assert disabled["result"]["isError"] is True
        assert disabled["result"]["content"][0]["text"] == "Unknown tool: get_skill"

        invalid = _rpc_result(
            await client.post(
                PATH,
                json=_versioned_rpc(protocol, "tools/call", {"name": "get_prompt", "arguments": {"unexpected": True}}),
                headers=headers,
            )
        )
        assert invalid["result"]["isError"] is True
        assert "Input validation error" in invalid["result"]["content"][0]["text"]

        called = _rpc_result(
            await client.post(
                PATH,
                json=_versioned_rpc(protocol, "tools/call", {"name": "get_prompt", "arguments": {}}),
                headers=headers,
            )
        )
        assert called["result"]["isError"] is False
        assert called["result"]["structuredContent"] == {
            "agent_id": AGENT_ID,
            "agent_name": "Sales Agent",
            "system_prompt": "You sell.",
            "blocks": [],
        }

        prompt = _rpc_result(
            await client.post(
                PATH, json=_versioned_rpc(protocol, "prompts/get", {"name": "agent-system-prompt"}), headers=headers
            )
        )
        assert prompt["result"]["messages"][0]["content"]["text"] == "You sell."


@pytest.mark.parametrize("protocol", ["2025-11-25", "2026-07-28"])
async def test_shared_protocol_server_does_not_cache_another_exposures_identity(mcp_client, protocol):
    open_client, state = mcp_client
    async with open_client() as client:
        headers = {**_auth(), "MCP-Protocol-Version": protocol}
        for name in ("sales-agent", "support-agent"):
            exposure, grant = state.active
            state.active = (replace(exposure, server_name=name, instructions=f"Instructions for {name}"), grant)
            method = "initialize" if protocol == "2025-11-25" else "server/discover"
            params = (
                {"protocolVersion": protocol, "capabilities": {}, "clientInfo": {"name": "test", "version": "1"}}
                if method == "initialize"
                else {}
            )
            result = _rpc_result(
                await client.post(PATH, json=_versioned_rpc(protocol, method, params), headers=headers)
            )["result"]
            info = (
                result["serverInfo"]
                if method == "initialize"
                else result["_meta"]["io.modelcontextprotocol/serverInfo"]
            )
            assert info["name"] == name
            assert result["instructions"] == f"Instructions for {name}"


async def test_rest_api_rejects_agent_mcp_tokens(monkeypatch):
    monkeypatch.setattr(routes.settings, "AGENT_MCP_PUBLIC_BASE_URL", BASE_URL)
    monkeypatch.setattr(routes.settings, "AGENT_MCP_TOKEN_SECRET", SecretStr("s" * 48))
    monkeypatch.setattr(config_settings.settings, "AUTH_SERVICE_ISSUER", None)
    monkeypatch.setattr(
        config_settings.settings, "AUTH0_USER_TRUSTED_ISSUER_AUDIENCES", f"{AUTH0_ISSUER}|https://api.agentflow.test"
    )
    with pytest.raises(HTTPException) as rejected:
        await auth_dependencies.get_current_user(
            Request({"type": "http", "headers": []}),
            HTTPAuthorizationCredentials(scheme="Bearer", credentials=_token()),
        )
    assert (rejected.value.status_code, rejected.value.detail) == (401, "Invalid user token")


class _FakeTool:
    name = "load_skill"
    auth = None
    supports_async = False

    def __init__(self, events: list[tuple[EventType, Any]]) -> None:
        self._events = events

    def validate_parameters(self, arguments: dict[str, Any]) -> dict[str, Any]:
        return arguments

    def run(self, *, input: dict[str, Any], stream: bool, runtime: Any):  # noqa: A002 - mirrors Tool.run
        events = self._events

        async def generator():
            for event_type, content in events:
                yield SimpleNamespace(type=event_type, call_id=runtime.execution.call_id, content=content)

        return generator()


def _context(available: frozenset[str]) -> AgentMcpRequestContext:
    return AgentMcpRequestContext(
        tenant=TENANT,
        agent_id=AGENT_ID,
        agent=SimpleNamespace(name="Sales Agent"),
        principal=SimpleNamespace(user_id=USER_ID),
        is_tenant_admin=False,
        exposure=_exposure(),
        grant_id=GRANT_ID,
        grant_user_id=USER_ID,
        client_id="client",
        resource=RESOURCE,
        available_tool_names=available,
        granted_scopes=frozenset({"agentflow:read"}),
    )


async def test_run_agent_tool_requires_the_agent_capability_and_returns_the_tool_result(monkeypatch):
    monkeypatch.setattr(tools, "require_tool_runtime_policy", lambda **_kwargs: None)

    with pytest.raises(tools.AgentMcpToolError, match="does not have the load_skill capability"):
        await tools.run_agent_tool(_context(frozenset({"retrieval"})), "load_skill", {"skill_name": "brand"})

    monkeypatch.setattr(tools.tool_registry, "get_tool", lambda _name: _FakeTool([(EventType.END, {"result": "body"})]))
    assert (
        await tools.run_agent_tool(_context(frozenset({"load_skill"})), "load_skill", {"skill_name": "brand"}) == "body"
    )

    monkeypatch.setattr(
        tools.tool_registry,
        "get_tool",
        lambda _name: _FakeTool([(EventType.ERROR, {"error_message": "Skill 'x' not found in this agent's catalog."})]),
    )
    with pytest.raises(tools.AgentMcpToolError, match="not found in this agent's catalog"):
        await tools.run_agent_tool(_context(frozenset({"load_skill"})), "load_skill", {"skill_name": "x"})


def test_enabled_tools_and_server_names_follow_the_exact_contract():
    assert validate_enabled_tools(["list_skills", "get_prompt"]) == ("get_prompt", "list_skills")
    assert validate_enabled_tools(["ask_agent", "get_prompt"]) == ("get_prompt", "ask_agent")
    # get_agent_run is ask_agent's companion, never independently selectable.
    with pytest.raises(ValueError, match=r"Unknown MCP tool name\(s\): get_agent_run"):
        validate_enabled_tools(["get_prompt", "get_agent_run"])
    with pytest.raises(ValueError, match="duplicates"):
        validate_enabled_tools(["get_prompt", "get_prompt"])
    assert default_server_name("Sales Agent") == "sales-agent"
    assert default_server_name("***") == "agentflow-agent"


def test_management_url_is_the_public_id_url_once_exposed(monkeypatch):
    monkeypatch.setattr(agent_mcp_exposure.settings, "AGENT_MCP_SERVER_ENABLED", True)
    monkeypatch.setattr(agent_mcp_exposure.settings, "AGENT_MCP_PUBLIC_BASE_URL", BASE_URL)

    exposed = agent_mcp_exposure._response(agent_db_id=AGENT_ID, agent_name="Sales Agent", exposure=_exposure())
    assert exposed.url == RESOURCE
    assert exposed.install is not None
    assert exposed.install.claude_code == f"claude mcp add --transport http sales-agent {RESOURCE}"

    unexposed = agent_mcp_exposure._response(agent_db_id=AGENT_ID, agent_name="Sales Agent", exposure=None)
    assert (unexposed.url, unexposed.install, unexposed.server_name) == (None, None, "sales-agent")


class _RecordingRegistry:
    """Stands in for the tool registry: records which agent tool ran with which arguments."""

    def __init__(self, results: dict[str, Any]) -> None:
        self.results = results
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def get_tool(self, name: str) -> Any:
        registry = self

        class _Tool(_FakeTool):
            def run(self, *, input: dict[str, Any], stream: bool, runtime: Any):  # noqa: A002 - mirrors Tool.run
                registry.calls.append((name, input))
                return _FakeTool([(EventType.END, {"result": registry.results[name]})]).run(
                    input=input, stream=stream, runtime=runtime
                )

        tool = _Tool([])
        tool.name = name
        return tool


async def test_knowledge_base_tools_run_the_agents_retrieval_and_document_tools(mcp_client, monkeypatch):
    open_client, state = mcp_client
    state.active = (
        _exposure(tools_enabled=("list_knowledgebases", "search_knowledgebase", "read_knowledgebase_document")),
        _grant(),
    )
    search_result = {"results": [{"source": "kb://kb-1/doc-1", "chunks": []}], "truncated": False}
    registry = _RecordingRegistry({"retrieval": search_result, "read_kb_document": "line 1\nline 2"})
    monkeypatch.setattr(tools, "tool_registry", registry)
    monkeypatch.setattr(tools, "require_tool_runtime_policy", lambda **_kwargs: None)

    seen_agents: list[str] = []

    async def fake_available(agent_id: str):
        seen_agents.append(agent_id)
        return [SimpleNamespace(id="kb-1", name="Playbooks", description=None)]

    monkeypatch.setattr(
        "agentflow_core.bundled.tools.internal.retrieval.available_knowledge_bases_for_agent", fake_available
    )

    async def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        async with open_client() as client:
            response = await client.post(
                PATH, json=_rpc("tools/call", {"name": name, "arguments": arguments}), headers=_auth()
            )
        return _rpc_result(response)["result"]

    listed = await call("list_knowledgebases", {})
    assert listed["structuredContent"] == {"knowledge_bases": [{"id": "kb-1", "name": "Playbooks", "description": ""}]}
    assert seen_agents == [AGENT_ID]

    searched = await call("search_knowledgebase", {"query": "renewal terms", "knowledge_bases": ["kb-1"], "limit": 3})
    assert searched["structuredContent"] == search_result

    document = await call("read_knowledgebase_document", {"source": "kb://kb-1/doc-1", "start_line": 2, "max_lines": 1})
    assert document["isError"] is False, document["content"]
    assert document["structuredContent"] == {"source": "kb://kb-1/doc-1", "content": "line 1\nline 2"}

    assert registry.calls == [
        ("retrieval", {"query": "renewal terms", "knowledge_bases": ["kb-1"], "limit": 3}),
        ("read_kb_document", {"source": "kb://kb-1/doc-1", "start_line": 2, "max_lines": 1}),
    ]

    malformed = await call("read_knowledgebase_document", {"source": "kb://kb-1/doc-1", "start_line": 0})
    assert malformed["isError"] is True
    assert len(registry.calls) == 2


async def test_knowledge_base_tools_respect_assignments_without_loading_optional_retrieval(monkeypatch):
    import builtins

    original_import = builtins.__import__

    def without_retrieval(name, *args, **kwargs):
        if name == "agentflow_core.bundled.tools.internal.retrieval":
            raise AssertionError("An unavailable retrieval capability must not import and register optional tools")
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", without_retrieval)
    context = _context(frozenset({"load_skill"}))
    assert await tools.TOOL_HANDLERS["list_knowledgebases"](context, {}) == {"knowledge_bases": []}
    with pytest.raises(tools.AgentMcpToolError, match="does not have the read_kb_document capability"):
        await tools.TOOL_HANDLERS["read_knowledgebase_document"](context, {"source": "kb://kb-1/doc-1"})
    with pytest.raises(tools.AgentMcpToolError, match="does not have the retrieval capability"):
        await tools.TOOL_HANDLERS["search_knowledgebase"](context, {"query": "x"})
