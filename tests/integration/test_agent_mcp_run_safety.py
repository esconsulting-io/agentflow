"""MCP retries keep one active turn, and rotating upstream credentials serialize across connections."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

from pydantic import SecretStr
import pytest
from sqlalchemy import text

from agentflow_core.agent_mcp.run_service import finish_run, run_request_key, start_or_reuse_run
from agentflow_core.app.mcp_server import delegation
from agentflow_core.app.mcp_server.oauth.upstream import UpstreamDelegationError, UpstreamTokens, UpstreamUser
from agentflow_core.database.connection import get_async_session, set_current_tenant, tenant_context
from agentflow_core.database.migration_models import Agent, AgentMcpExposure, AgentMcpGrant
from agentflow_core.utils.encryption import get_encryption_service

pytestmark = [pytest.mark.integration, pytest.mark.database]


_LOGIN = SimpleNamespace(upstream=SimpleNamespace(recorded_issuer="https://login.agentflow.test"))


@dataclass(frozen=True)
class Grant:
    id: str
    user_id: str
    tenant: str


@pytest.fixture
async def grant(disposable_processing_tenant: str, monkeypatch: pytest.MonkeyPatch) -> AsyncIterator[Grant]:
    async with tenant_context(disposable_processing_tenant):
        monkeypatch.setenv("ENCRYPTION_KEY", "0" * 64)
        get_encryption_service.cache_clear()
        agent_id, grant_id = str(uuid4()), str(uuid4())
        public_id = "agx_" + uuid4().hex[:22]
        user_id = f"auth0|{uuid4()}"
        async with get_async_session() as session, session.begin():
            session.add(Agent(id=agent_id, name=f"McpSafety{uuid4().hex}", is_system_agent=False))
            await session.flush()
            session.add(
                AgentMcpExposure(
                    agent_id=agent_id,
                    public_id=public_id,
                    enabled=True,
                    enabled_tools=["ask_agent"],
                    server_name="safety",
                    created_by_user_id=user_id,
                    updated_by_user_id=user_id,
                )
            )
            await session.flush()
            session.add(
                AgentMcpGrant(
                    id=grant_id,
                    agent_id=agent_id,
                    public_id=public_id,
                    user_id=user_id,
                    user_permissions=[],
                    client_id="safety-client",
                    redirect_uri="http://localhost/callback",
                    scope="agentflow:mcp",
                    upstream_refresh_token_encrypted=delegation.encrypt_upstream_token("rt-1"),
                )
            )
        try:
            yield Grant(id=grant_id, user_id=user_id, tenant=disposable_processing_tenant)
        finally:
            async with tenant_context(disposable_processing_tenant), get_async_session() as session, session.begin():
                await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            get_encryption_service.cache_clear()


@pytest.mark.parametrize(
    ("status", "created_minutes", "updated_minutes", "reuse"),
    [
        ("running", 20, 20, True),
        ("running", 40, 40, True),
        ("completed", 40, 1, True),
        ("completed", 40, 20, False),
    ],
)
async def test_retry_window_applies_to_completion_not_active_turns(
    grant: Grant,
    status: str,
    created_minutes: int,
    updated_minutes: int,
    reuse: bool,
) -> None:
    key = uuid4().hex
    original, created = await start_or_reuse_run(grant_id=grant.id, request_key=key, conversation_id=None)
    assert created
    if status == "completed":
        await finish_run(run_id=original.id, status="completed", conversation_id=None, result={"answer": "Done"})
    async with get_async_session() as session, session.begin():
        await session.execute(
            text(
                "UPDATE agent_mcp_runs SET created_at = now() - CAST(:created_age AS interval), "
                "updated_at = now() - CAST(:updated_age AS interval) "
                "WHERE id = :id"
            ),
            {
                "id": original.id,
                "created_age": timedelta(minutes=created_minutes),
                "updated_age": timedelta(minutes=updated_minutes),
            },
        )
    retried, created = await start_or_reuse_run(grant_id=grant.id, request_key=key, conversation_id=None)
    assert created is not reuse
    assert (retried.id == original.id) is reuse


async def test_only_explicit_new_request_identity_starts_a_second_unfinished_turn(grant: Grant) -> None:
    key = run_request_key(conversation_id=None, message="Create Acme", request_id=None)
    original, _created = await start_or_reuse_run(grant_id=grant.id, request_key=key, conversation_id=None)
    explicit_retry, created = await start_or_reuse_run(
        grant_id=grant.id,
        request_key=run_request_key(conversation_id=None, message="Create Acme", request_id=str(uuid4())),
        conversation_id=None,
    )
    assert created is True
    assert explicit_retry.id != original.id


async def test_concurrent_jobs_never_redeem_the_same_rotating_upstream_token(
    grant: Grant,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_entered, release_first, second_entered = asyncio.Event(), asyncio.Event(), asyncio.Event()
    redeemed: list[str] = []

    async def refresh(_config, token):
        redeemed.append(token)
        if len(redeemed) == 1:
            first_entered.set()
            await release_first.wait()
        else:
            second_entered.set()
        return UpstreamTokens(access_token="access-token", id_token=None, refresh_token=f"rt-{len(redeemed) + 1}")

    async def resolve(_config, _tokens):
        return UpstreamUser(
            principal=SimpleNamespace(user_id=grant.user_id),
            subject=grant.user_id,
            login_issuer=_LOGIN.upstream.recorded_issuer,
            tenant=grant.tenant,
            email=None,
            name=None,
            permissions=(),
        )

    async def blocked_on_grant_row():
        # Observe PostgreSQL's actual lock wait, rather than infer serialization from elapsed time.
        async with get_async_session() as session:
            while not second_entered.is_set():
                waiting = await session.scalar(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity "
                        "WHERE datname = current_database() AND wait_event_type = 'Lock' "
                        "AND query LIKE '%agent_mcp_grants%')"
                    )
                )
                if waiting:
                    return
                await session.execute(text("SELECT pg_stat_clear_snapshot()"))

    monkeypatch.setattr(delegation, "load_oauth_server_config", lambda: _LOGIN)
    monkeypatch.setattr(delegation, "refresh_upstream_tokens", refresh)
    monkeypatch.setattr(delegation, "resolve_upstream_user", resolve)
    first = asyncio.create_task(
        delegation.delegated_user(grant_id=grant.id, user_id=grant.user_id, tenant=grant.tenant)
    )
    second = None
    observer = None
    try:
        await asyncio.wait_for(first_entered.wait(), 5)
        second = asyncio.create_task(
            delegation.delegated_user(grant_id=grant.id, user_id=grant.user_id, tenant=grant.tenant)
        )
        observer = asyncio.create_task(blocked_on_grant_row())
        await asyncio.wait_for(observer, 5)
        release_first.set()
        users = await asyncio.wait_for(asyncio.gather(first, second), 5)
        assert [user.access_token for user in users] == ["access-token", "access-token"]
        assert redeemed == ["rt-1", "rt-2"]
        async with get_async_session() as session:
            encrypted = await session.scalar(
                text("SELECT upstream_refresh_token_encrypted FROM agent_mcp_grants WHERE id = :id"), {"id": grant.id}
            )
        assert get_encryption_service().decrypt(encrypted) == "rt-3"
    finally:
        release_first.set()
        pending = [task for task in (first, second, observer) if task is not None]
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.parametrize("reconnect", [True, False])
async def test_refresh_rejection_persists_only_permanent_credential_removal(
    grant: Grant,
    monkeypatch: pytest.MonkeyPatch,
    reconnect: bool,
) -> None:
    async def reject(_config, _token):
        raise UpstreamDelegationError("Rejected", reconnect=reconnect)

    monkeypatch.setattr(delegation, "load_oauth_server_config", lambda: _LOGIN)
    monkeypatch.setattr(delegation, "refresh_upstream_tokens", reject)
    with pytest.raises(UpstreamDelegationError) as error:
        await delegation.delegated_user(grant_id=grant.id, user_id=grant.user_id, tenant=grant.tenant)
    assert error.value.reconnect is reconnect
    async with get_async_session() as session:
        encrypted = await session.scalar(
            text("SELECT upstream_refresh_token_encrypted FROM agent_mcp_grants WHERE id = :id"), {"id": grant.id}
        )
    if reconnect:
        assert encrypted is None
    else:
        assert get_encryption_service().decrypt(encrypted) == "rt-1"


@pytest.mark.parametrize("grant_type", ["authorization_code", "refresh_token"])
@pytest.mark.parametrize(
    "upstream_state", ["demoted", "revoked", "provider_outage", "verification_outage", "user_changed", "tenant_changed"]
)
async def test_mcp_token_issuance_uses_current_authority_and_preserves_retryable_exchange(
    grant: Grant,
    monkeypatch: pytest.MonkeyPatch,
    grant_type: str,
    upstream_state: str,
) -> None:
    from urllib.parse import parse_qs

    from fastapi import FastAPI, HTTPException
    import httpx

    from agentflow_core.agent_mcp.tokens import (
        hash_opaque_token,
        new_opaque_token,
        pkce_s256_challenge,
        verify_access_token,
    )
    from agentflow_core.app.mcp_server.oauth import routes, upstream
    from agentflow_core.app.middleware.auth import principals as auth_principals, routing as auth_routing
    from agentflow_core.config.settings import AUTH_CLAIM_NAMESPACE, settings
    from agentflow_core.identity.authorization import scope_values_include_scope
    from agentflow_core.knowledge.access_policy import can_read_knowledge_base
    from tests.fixtures.principals import authenticated_principal_fixture

    base_url = "https://api.agentflow.test"
    auth0_issuer = "https://login.agentflow.test/"
    for name, value in {
        "AGENT_MCP_PUBLIC_BASE_URL": base_url,
        "AGENT_MCP_TOKEN_SECRET": SecretStr("s" * 48),
        "AGENT_MCP_AUTH0_ISSUER": auth0_issuer,
        "AGENT_MCP_AUTH0_CLIENT_ID": "auth0-client",
        "AGENT_MCP_AUTH0_CLIENT_SECRET": SecretStr("auth0-secret"),
        "AGENT_MCP_AUTH0_AUDIENCE": "https://api.example.test",
    }.items():
        monkeypatch.setattr(settings, name, value)
    code, refresh_token = new_opaque_token(grant.tenant), new_opaque_token(grant.tenant)
    verifier = "v" * 64
    async with get_async_session() as session, session.begin():
        await session.execute(
            text(
                "UPDATE agent_mcp_grants SET user_permissions = '[\"agentflow:admin\"]'::jsonb, "
                "code_hash = :code_hash, code_challenge = :challenge, code_expires_at = now() + interval '1 minute', "
                "refresh_token_hash = :refresh_hash, refresh_expires_at = now() + interval '1 hour' WHERE id = :id"
            ),
            {
                "id": grant.id,
                "code_hash": hash_opaque_token(code),
                "challenge": pkce_s256_challenge(verifier),
                "refresh_hash": hash_opaque_token(refresh_token),
            },
        )
        public_id = await session.scalar(
            text("SELECT public_id FROM agent_mcp_grants WHERE id = :id"), {"id": grant.id}
        )
    current_state = upstream_state
    redeemed: list[str] = []

    def auth0(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"{auth0_issuer}oauth/token"
        redeemed.append(parse_qs(request.content.decode())["refresh_token"][0])
        if current_state == "revoked":
            return httpx.Response(403, json={"error": "invalid_grant"})
        if current_state == "provider_outage":
            return httpx.Response(503, json={"error": "temporarily_unavailable"})
        return httpx.Response(
            200, json={"access_token": "fresh-auth0-token", "refresh_token": f"rt-{len(redeemed) + 1}"}
        )

    async def verify(_request, token, *, purpose):
        assert (token, purpose) == ("fresh-auth0-token", "user")
        if current_state == "verification_outage":
            raise HTTPException(status_code=503, detail="Identity verifier unavailable")
        return "user", {
            "sub": "auth0|another-user" if current_state == "user_changed" else grant.user_id,
            f"{AUTH_CLAIM_NAMESPACE}permissions": ["agentflow:agent:chat"],
        }

    async def build(claims, *, raw_token, request):
        tenant = "another-tenant" if current_state == "tenant_changed" else grant.tenant
        # Mirror the verified principal owner's context binding so a missing restoration sends the subsequent
        # grant lookup to an unprovisioned foreign tenant and fails this security regression.
        set_current_tenant(tenant)
        return authenticated_principal_fixture(user_id=claims["sub"], tenant_name=tenant)

    monkeypatch.setattr(upstream, "upstream_transport", httpx.MockTransport(auth0))
    monkeypatch.setattr(auth_routing, "verify_token_for_request", verify)
    monkeypatch.setattr("agentflow_core.app.mcp_server.oauth.upstream.verify_token_for_request", verify)
    monkeypatch.setattr(auth_principals, "build_user_principal", build)
    monkeypatch.setattr("agentflow_core.app.mcp_server.oauth.upstream.build_user_principal", build)
    request_data = {"grant_type": grant_type, "client_id": "safety-client", "resource": f"{base_url}/mcp/x/{public_id}"}
    if grant_type == "authorization_code":
        request_data.update(code=code, redirect_uri="http://localhost/callback", code_verifier=verifier)
    else:
        request_data["refresh_token"] = refresh_token
    app = FastAPI()
    app.include_router(routes.router)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url) as client:
        response = await client.post("/oauth/token", data=request_data)
        if upstream_state == "demoted":
            assert response.status_code == 200
            claims = verify_access_token(response.json()["access_token"], resource=request_data["resource"])
            assert claims.permissions == ("agentflow:agent:chat",)
            assert not can_read_knowledge_base(
                SimpleNamespace(is_public=False, created_by_user_id="another-user"),
                user_id=grant.user_id,
                is_tenant_admin=scope_values_include_scope(claims.permissions, "agentflow:admin"),
            )
        elif upstream_state in {"revoked", "user_changed", "tenant_changed"}:
            assert (response.status_code, response.json()["error"]) == (400, "invalid_grant")
        else:
            assert (response.status_code, response.json()["error"]) == (503, "temporarily_unavailable")
            # A provider/verifier outage must not consume the client's code or rotating refresh token.
            current_state = "demoted"
            retried = await client.post("/oauth/token", data=request_data)
            assert retried.status_code == 200
            claims = verify_access_token(retried.json()["access_token"], resource=request_data["resource"])
            assert claims.permissions == ("agentflow:agent:chat",)
        async with get_async_session() as session:
            row = (
                await session.execute(
                    text(
                        "SELECT revoked_at, upstream_refresh_token_encrypted, user_permissions "
                        "FROM agent_mcp_grants WHERE id = :id"
                    ),
                    {"id": grant.id},
                )
            ).one()
        if upstream_state in {"revoked", "user_changed", "tenant_changed"}:
            assert row.revoked_at is not None
            assert row.upstream_refresh_token_encrypted is None
        else:
            assert row.revoked_at is None
            assert row.user_permissions == ["agentflow:agent:chat"]
            expected_tokens = ["rt-1", "rt-2"] if upstream_state == "verification_outage" else ["rt-1", "rt-1"]
            if upstream_state == "demoted":
                expected_tokens = ["rt-1"]
            assert redeemed == expected_tokens


@pytest.mark.parametrize(
    ("grant_scope", "token_scope", "can_run"),
    [
        ("agentflow:mcp", "agentflow:mcp", False),
        ("agentflow:read", "agentflow:read", False),
        ("agentflow:read", "agentflow:read agentflow:run", False),
        ("agentflow:read agentflow:run", "agentflow:read", False),
        ("agentflow:read agentflow:run", "agentflow:read agentflow:run", True),
        ("agentflow:read agentflow:run", "agentflow:mcp", True),
        ("agentflow:read", "agentflow:mcp", False),
    ],
)
async def test_exposure_expansion_never_widens_existing_consent(
    grant: Grant, monkeypatch: pytest.MonkeyPatch, grant_scope: str, token_scope: str, can_run: bool
) -> None:
    """A real stored grant fences both discovery and execution after an admin enables agent runs."""
    from fastapi import FastAPI
    import httpx
    from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

    from agentflow_core.agent_mcp.tokens import mint_access_token
    from agentflow_core.app.mcp_server import routes
    from agentflow_core.app.mcp_server.server import agent_mcp_server
    from agentflow_core.config.settings import settings
    from tests.fixtures.principals import authenticated_principal_fixture

    base_url = "https://api.agentflow.test"
    login_issuer = "https://idp.example.test/realms/acme"
    monkeypatch.setattr(settings, "AGENT_MCP_PUBLIC_BASE_URL", base_url)
    monkeypatch.setattr(settings, "AGENT_MCP_TOKEN_SECRET", SecretStr("s" * 48))
    monkeypatch.setattr(settings, "AGENT_MCP_OIDC_ISSUER", login_issuer)
    async with get_async_session() as session, session.begin():
        await session.execute(
            text("UPDATE agent_mcp_grants SET scope = :scope WHERE id = :id"),
            {"scope": grant_scope, "id": grant.id},
        )
        row = (
            await session.execute(
                text("SELECT agent_id, public_id FROM agent_mcp_grants WHERE id = :id"), {"id": grant.id}
            )
        ).one()
        await session.execute(
            text(
                'UPDATE agent_mcp_exposures SET enabled_tools = \'["get_prompt", "ask_agent"]\'::jsonb '
                "WHERE agent_id = :id"
            ),
            {"id": row.agent_id},
        )
    principal = authenticated_principal_fixture(user_id=grant.user_id, tenant_name=grant.tenant)

    async def user_principal(_claims, *, raw_token, request):
        del raw_token, request
        return principal

    async def get_agent(_id):
        return SimpleNamespace(
            _db_agent_id=row.agent_id,
            name="Consent test",
            description="",
            resolve_selected_tool_names=lambda _selection: set(),
        )

    async def is_admin(_principal):
        return False

    monkeypatch.setattr(routes, "build_user_principal", user_principal)
    monkeypatch.setattr("agentflow_core.app.endpoints.shared.get_agent_by_id", get_agent)
    monkeypatch.setattr("agentflow_core.app.mcp_server.tools.get_agent_by_id", get_agent)
    monkeypatch.setattr("agentflow_core.app.mcp_server.oauth.routes.get_agent_by_id", get_agent)
    monkeypatch.setattr("agentflow_core.app.mcp_server.routes.get_agent_by_id", get_agent)
    monkeypatch.setattr("agentflow_core.app.endpoints.request_context.resolve_request_tool_context_admin", is_admin)
    monkeypatch.setattr("agentflow_core.app.mcp_server.routes.resolve_request_tool_context_admin", is_admin)
    monkeypatch.setattr("agentflow_core.app.mcp_server.oauth.routes.resolve_request_tool_context_admin", is_admin)
    resource = f"{base_url}/mcp/x/{row.public_id}"
    token, _ = mint_access_token(
        resource=resource,
        subject=grant.user_id,
        tenant=grant.tenant,
        public_id=row.public_id,
        grant_id=grant.id,
        client_id="safety-client",
        scope=token_scope,
        email=None,
        name=None,
        permissions=(),
        login_issuer=login_issuer,
    )
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json, text/event-stream"}
    manager = StreamableHTTPSessionManager(app=agent_mcp_server, stateless=True, json_response=True)
    monkeypatch.setattr(routes, "agent_mcp_session_manager", manager)
    app = FastAPI()
    app.include_router(routes.router)
    async with manager.run(), httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url=base_url) as client:
        response = await client.post(
            resource, headers=headers, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        assert response.status_code == 200, response.text
        names = [tool["name"] for tool in response.json()["result"]["tools"]]
        assert names == (["get_prompt", "ask_agent", "get_agent_run"] if can_run else ["get_prompt"])
        if not can_run:
            blocked = await client.post(
                resource,
                headers=headers,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "ask_agent", "arguments": {"message": "Create a record"}},
                },
            )
            assert blocked.status_code == 403
            assert blocked.json()["error"] == "insufficient_scope"
            assert 'scope="agentflow:run"' in blocked.headers["www-authenticate"]


@pytest.mark.parametrize("issuer_setting", ["AGENT_MCP_OIDC_ISSUER", "AGENT_MCP_AUTH0_ISSUER"])
async def test_connected_apps_api_lists_and_revokes_only_the_signed_in_users_grants(
    grant: Grant, monkeypatch: pytest.MonkeyPatch, issuer_setting: str
) -> None:
    from fastapi import FastAPI
    import httpx

    from agentflow_core.app.endpoints import agent_mcp_exposure
    from agentflow_core.app.middleware.auth import get_current_user
    from agentflow_core.config.settings import settings
    from agentflow_core.utils.principal_ref import PrincipalRef
    from tests.fixtures.principals import authenticated_principal_fixture

    foreign_id = str(uuid4())
    issuer = "https://login.agentflow.test/"
    # Under the deprecated settings, connections that record no issuer are still the user's.
    login_issuer = issuer.rstrip("/") if issuer_setting == "AGENT_MCP_OIDC_ISSUER" else None
    async with get_async_session() as session, session.begin():
        row = (
            await session.execute(
                text("UPDATE agent_mcp_grants SET login_issuer = :issuer WHERE id = :id RETURNING agent_id, public_id"),
                {"id": grant.id, "issuer": login_issuer},
            )
        ).one()
        session.add(
            AgentMcpGrant(
                id=foreign_id,
                agent_id=row.agent_id,
                public_id=row.public_id,
                user_id="auth0|foreign-owner",
                login_issuer=login_issuer,
                user_permissions=[],
                client_id="foreign-client",
                redirect_uri="http://localhost/callback",
                scope="agentflow:read",
            )
        )

    revoked_upstream = []

    async def revoke_upstream(revoked):
        revoked_upstream.append(get_encryption_service().decrypt(revoked.upstream_refresh_token_encrypted))

    monkeypatch.setattr(agent_mcp_exposure, "end_upstream_session", revoke_upstream)
    monkeypatch.setattr(settings, issuer_setting, issuer)
    principal = authenticated_principal_fixture(
        identity=PrincipalRef(provider="auth0", issuer=issuer, subject=grant.user_id, kind="human"),
        tenant_name=grant.tenant,
    )
    from agentflow_core.app.api_errors import ApiError, api_error_handler

    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(agent_mcp_exposure.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = lambda: principal
    path = "/api/v1/agent-mcp-connections"
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://api.agentflow.test"
    ) as client:
        listed = await client.get(path)
        assert listed.status_code == 200
        assert [item["id"] for item in listed.json()] == [grant.id]
        assert set(listed.json()[0]) == {
            "id",
            "agent_id",
            "agent_name",
            "client_id",
            "client_name",
            "scope",
            "created_at",
            "last_used_at",
        }
        assert "x-next-cursor" not in listed.headers
        assert (await client.get(path, params={"limit": 101})).status_code == 422
        # Old clients' offset pages are served for one release (ES-1039); mixing offset and cursor is refused.
        past_end = await client.get(path, params={"offset": 1})
        assert past_end.status_code == 200 and past_end.json() == []
        assert (await client.get(path, params={"offset": 1, "cursor": "any"})).status_code == 400
        assert (await client.get(path, params={"cursor": "not-a-cursor"})).status_code == 400
        original_principal = principal
        principal = authenticated_principal_fixture(
            identity=PrincipalRef(
                provider="auth0", issuer="https://another-login.test", subject=grant.user_id, kind="human"
            ),
            tenant_name=grant.tenant,
        )
        assert (await client.get(path)).status_code == 403
        assert (await client.delete(f"{path}/{grant.id}")).status_code == 403
        principal = original_principal
        assert (await client.delete(f"{path}/{foreign_id}")).status_code == 404
        assert (await client.delete(f"{path}/{grant.id}")).status_code == 204
        assert (await client.get(path)).json() == []
        assert (await client.delete(f"{path}/{grant.id}")).status_code == 404

        # Keyset pages: three live grants with one created_at resume by id, each exactly once, newest first.
        paged_ids = sorted((str(uuid4()) for _ in range(3)), reverse=True)
        async with get_async_session() as session, session.begin():
            for paged_id in paged_ids:
                session.add(
                    AgentMcpGrant(
                        id=paged_id,
                        agent_id=row.agent_id,
                        public_id=row.public_id,
                        user_id=grant.user_id,
                        login_issuer=login_issuer,
                        user_permissions=[],
                        client_id=f"client-{paged_id}",
                        redirect_uri="http://localhost/callback",
                        scope="agentflow:read",
                        created_at=datetime(2026, 11, 1, tzinfo=timezone.utc),
                    )
                )
        first = await client.get(path, params={"limit": 2})
        assert [item["id"] for item in first.json()] == paged_ids[:2]
        second = await client.get(path, params={"limit": 2, "cursor": first.headers["x-next-cursor"]})
        assert [item["id"] for item in second.json()] == paged_ids[2:]
        assert "x-next-cursor" not in second.headers
    assert revoked_upstream == ["rt-1"]
    async with get_async_session() as session:
        rows = (
            await session.execute(
                text(
                    "SELECT id, revoked_at, upstream_refresh_token_encrypted "
                    "FROM agent_mcp_grants WHERE id IN (:own, :foreign)"
                ),
                {"own": grant.id, "foreign": foreign_id},
            )
        ).all()
    by_id = {row.id: row for row in rows}
    assert by_id[grant.id].revoked_at is not None
    assert by_id[grant.id].upstream_refresh_token_encrypted is None
    assert by_id[foreign_id].revoked_at is None


async def test_legacy_grant_migration_preserves_current_capabilities_and_offline_access(grant: Grant) -> None:
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    read_agent, read_grant, explicit_read_grant = str(uuid4()), str(uuid4()), str(uuid4())
    read_public = "agx_" + uuid4().hex[:22]
    async with get_async_session() as session, session.begin():
        run_exposure = (
            await session.execute(
                text("SELECT agent_id,public_id FROM agent_mcp_grants WHERE id=:id"), {"id": grant.id}
            )
        ).one()
        await session.execute(
            text("UPDATE agent_mcp_grants SET scope='agentflow:mcp offline_access' WHERE id=:id"), {"id": grant.id}
        )
        session.add(Agent(id=read_agent, name=f"read-{uuid4().hex}", is_system_agent=False))
        await session.flush()
        session.add(
            AgentMcpExposure(
                agent_id=read_agent,
                public_id=read_public,
                enabled=True,
                enabled_tools=["get_prompt"],
                server_name="read-consent",
                created_by_user_id=grant.user_id,
                updated_by_user_id=grant.user_id,
            )
        )
        await session.flush()
        for ident, agent_id, public, scope in [
            (read_grant, read_agent, read_public, "agentflow:mcp"),
            (explicit_read_grant, run_exposure.agent_id, run_exposure.public_id, "agentflow:read"),
        ]:
            session.add(
                AgentMcpGrant(
                    id=ident,
                    agent_id=agent_id,
                    public_id=public,
                    user_id=grant.user_id,
                    user_permissions=[],
                    client_id="migration-client",
                    redirect_uri="http://localhost/callback",
                    scope=scope,
                )
            )
    migration = import_module("agentflow_core.migrations.versions.0440_snapshot_agent_mcp_grant_scopes")

    def upgrade(connection):
        previous = migration.op
        migration.op = Operations(MigrationContext.configure(connection))
        try:
            migration.upgrade()
        finally:
            migration.op = previous

    try:
        async with get_async_session() as session, session.begin():
            await (await session.connection()).run_sync(upgrade)
            rows = (
                await session.execute(
                    text("SELECT id,scope FROM agent_mcp_grants WHERE id IN (:run,:read,:explicit)"),
                    {"run": grant.id, "read": read_grant, "explicit": explicit_read_grant},
                )
            ).all()
            assert {row.id: row.scope for row in rows} == {
                grant.id: "agentflow:read agentflow:run offline_access",
                read_grant: "agentflow:read",
                explicit_read_grant: "agentflow:read",
            }
            await session.execute(
                text(
                    'UPDATE agent_mcp_exposures SET enabled_tools=\'["get_prompt","ask_agent"]\'::jsonb '
                    "WHERE agent_id=:id"
                ),
                {"id": read_agent},
            )
            assert (
                await session.scalar(text("SELECT scope FROM agent_mcp_grants WHERE id=:id"), {"id": read_grant})
                == "agentflow:read"
            )
    finally:
        async with get_async_session() as session, session.begin():
            await session.execute(text("DELETE FROM agents WHERE id=:id"), {"id": read_agent})
            await session.execute(text("DELETE FROM agent_mcp_grants WHERE id=:id"), {"id": explicit_read_grant})


async def test_expired_run_lease_fences_old_owner_without_replaying_uncertain_side_effects(grant: Grant) -> None:
    from agentflow_core.agent_mcp.run_service import get_run, maintain_runs, renew_run_lease

    owner_a, owner_b = str(uuid4()), str(uuid4())
    key_a, key_b = uuid4().hex, uuid4().hex
    abandoned, _ = await start_or_reuse_run(
        grant_id=grant.id, request_key=key_a, conversation_id=None, owner_id=owner_a
    )
    live, _ = await start_or_reuse_run(grant_id=grant.id, request_key=key_b, conversation_id=None, owner_id=owner_b)
    assert not await renew_run_lease(run_id=live.id, owner_id=owner_a)
    assert not await finish_run(
        run_id=live.id, owner_id=owner_a, status="completed", conversation_id=None, result={"answer": "wrong owner"}
    )
    async with get_async_session() as session, session.begin():
        await session.execute(
            text("UPDATE agent_mcp_runs SET lease_expires_at=now()-interval '1 second' WHERE id=:id"),
            {"id": abandoned.id},
        )
    assert not await renew_run_lease(run_id=abandoned.id, owner_id=owner_a)
    assert await renew_run_lease(run_id=live.id, owner_id=owner_b)
    expired, deleted = await maintain_runs()
    assert (expired, deleted) == (1, 0)
    orphan = await get_run(run_id=abandoned.id, grant_id=grant.id)
    assert orphan is not None and orphan.status == "failed"
    assert orphan.result is not None and orphan.result["completion_uncertain"] is True
    assert not await finish_run(
        run_id=abandoned.id,
        owner_id=owner_a,
        status="completed",
        conversation_id=None,
        result={"answer": "late result"},
    )
    retried, created = await start_or_reuse_run(
        grant_id=grant.id, request_key=key_a, conversation_id=None, owner_id=owner_b
    )
    assert (retried.id, created) == (abandoned.id, False)
    assert await finish_run(
        run_id=live.id, owner_id=owner_b, status="completed", conversation_id=None, result={"answer": "Done"}
    )
    assert (await get_run(run_id=live.id, grant_id=grant.id)).status == "completed"


async def test_run_retention_is_bounded_and_preserves_live_and_uncertain_request_identities(grant: Grant) -> None:
    from agentflow_core.agent_mcp.run_service import maintain_runs

    for _ in range(3):
        run, _ = await start_or_reuse_run(grant_id=grant.id, request_key=uuid4().hex, conversation_id=None)
        await finish_run(
            run_id=run.id, status="completed", conversation_id=None, result={"answer": "large private answer"}
        )
    live, _ = await start_or_reuse_run(grant_id=grant.id, request_key=uuid4().hex, conversation_id=None)
    orphan, _ = await start_or_reuse_run(grant_id=grant.id, request_key=uuid4().hex, conversation_id=None)
    async with get_async_session() as session, session.begin():
        await session.execute(
            text("UPDATE agent_mcp_runs SET lease_expires_at=now()-interval '1 second' WHERE id=:id"), {"id": orphan.id}
        )
    assert await maintain_runs() == (1, 0)
    async with get_async_session() as session, session.begin():
        await session.execute(
            text(
                "UPDATE agent_mcp_runs SET created_at=now()-interval '40 days', "
                "updated_at=now()-interval '40 days' WHERE grant_id=:id"
            ),
            {"id": grant.id},
        )
    assert await maintain_runs(limit=2) == (0, 2)
    assert await maintain_runs(limit=2) == (0, 1)
    async with get_async_session() as session:
        remaining = (
            (await session.execute(text("SELECT id FROM agent_mcp_runs WHERE grant_id=:id"), {"id": grant.id}))
            .scalars()
            .all()
        )
    assert set(remaining) == {live.id, orphan.id}
    async with get_async_session() as session, session.begin():
        await session.execute(text("UPDATE agent_mcp_grants SET revoked_at=now() WHERE id=:id"), {"id": grant.id})
    assert await maintain_runs(limit=2) == (0, 1)


async def test_run_lease_upgrade_gives_existing_workers_grace_without_failing_their_run(grant: Grant) -> None:
    from importlib import import_module

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    module = import_module("agentflow_core.migrations.versions.0443_agent_mcp_run_leases")

    def migration(connection, direction):
        original = module.op
        module.op = Operations(MigrationContext.configure(connection))
        try:
            getattr(module, direction)()
        finally:
            module.op = original

    run, _ = await start_or_reuse_run(grant_id=grant.id, request_key=uuid4().hex, conversation_id=None)
    async with get_async_session() as session, session.begin():
        connection = await session.connection()
        await connection.run_sync(migration, "downgrade")
        await connection.run_sync(migration, "upgrade")
        row = (
            await session.execute(
                text(
                    "SELECT status,lease_owner_id,lease_expires_at>now()+interval '29 minutes' AS grace "
                    "FROM agent_mcp_runs WHERE id=:id"
                ),
                {"id": run.id},
            )
        ).one()
    assert (row.status, row.lease_owner_id, row.grace) == ("running", None, True)


@pytest.mark.parametrize("operation", ["renew", "finish"])
async def test_run_owner_cannot_renew_or_finish_after_lease_expires_during_row_lock_wait(grant: Grant, operation: str):
    import asyncio

    from agentflow_core.agent_mcp.run_service import renew_run_lease

    owner = str(uuid4())
    run, _ = await start_or_reuse_run(grant_id=grant.id, request_key=uuid4().hex, conversation_id=None, owner_id=owner)
    async with get_async_session() as session, session.begin():
        await session.execute(
            text("UPDATE agent_mcp_runs SET lease_expires_at=clock_timestamp()+interval '1 hour' WHERE id=:id"),
            {"id": run.id},
        )
    async with get_async_session() as holder, holder.begin():
        await holder.execute(text("SELECT id FROM agent_mcp_runs WHERE id=:id FOR UPDATE"), {"id": run.id})
        holder_pid = await holder.scalar(text("SELECT pg_backend_pid()"))
        action = (
            renew_run_lease(run_id=run.id, owner_id=owner)
            if operation == "renew"
            else finish_run(
                run_id=run.id, owner_id=owner, status="completed", conversation_id=None, result={"answer": "Late"}
            )
        )
        task = asyncio.create_task(action)
        try:
            async with get_async_session() as observer, asyncio.timeout(2):
                while not await observer.scalar(
                    text(
                        "SELECT EXISTS (SELECT 1 FROM pg_locks waiting JOIN pg_locks holding USING (transactionid) "
                        "WHERE holding.pid=:holder_pid AND holding.granted AND NOT waiting.granted)"
                    ),
                    {"holder_pid": holder_pid},
                ):
                    await asyncio.sleep(0.005)
            await holder.execute(
                text("UPDATE agent_mcp_runs SET lease_expires_at=clock_timestamp() WHERE id=:id"),
                {"id": run.id},
            )
        except BaseException:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            raise
    assert await task is False
