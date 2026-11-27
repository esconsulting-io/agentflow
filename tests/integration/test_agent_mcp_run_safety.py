"""MCP retries keep one active turn, and rotating upstream credentials serialize across connections."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text

from app.mcp_server import delegation
from app.mcp_server.oauth.upstream import Auth0Tokens, UpstreamDelegationError, UpstreamUser
from framework.agent_mcp.run_service import finish_run, run_request_key, start_or_reuse_run
from framework.database.connection import get_async_session, set_current_tenant, tenant_context
from framework.database.migration_models import Agent, AgentMcpExposure, AgentMcpGrant
from framework.utils.encryption import get_encryption_service

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]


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
        return Auth0Tokens(access_token="access-token", id_token=None, refresh_token=f"rt-{len(redeemed) + 1}")

    async def resolve(_config, _tokens):
        return UpstreamUser(
            principal=SimpleNamespace(user_id=grant.user_id),
            subject=grant.user_id,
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

    monkeypatch.setattr(delegation, "load_oauth_server_config", lambda: SimpleNamespace())
    monkeypatch.setattr(delegation, "refresh_auth0_tokens", refresh)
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

    monkeypatch.setattr(delegation, "load_oauth_server_config", lambda: SimpleNamespace())
    monkeypatch.setattr(delegation, "refresh_auth0_tokens", reject)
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

    from app.endpoints.principal_guards import scope_values_include_scope
    from app.mcp_server.oauth import routes, upstream
    from app.middleware import auth0_middleware
    from config.settings import AUTH0_CLAIM_NAMESPACE, settings
    from framework.agent_mcp.tokens import hash_opaque_token, new_opaque_token, pkce_s256_challenge, verify_access_token
    from framework.knowledge.access_policy import can_read_knowledge_base
    from tests.fixtures.principals import authenticated_principal_fixture

    base_url = "https://api.agentflow.test"
    auth0_issuer = "https://login.agentflow.test/"
    for name, value in {
        "AGENT_MCP_PUBLIC_BASE_URL": base_url,
        "AGENT_MCP_TOKEN_SECRET": "s" * 48,
        "AGENT_MCP_AUTH0_ISSUER": auth0_issuer,
        "AGENT_MCP_AUTH0_CLIENT_ID": "auth0-client",
        "AGENT_MCP_AUTH0_CLIENT_SECRET": "auth0-secret",
        "AGENT_MCP_AUTH0_AUDIENCE": "https://api.syncly.test",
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
            f"{AUTH0_CLAIM_NAMESPACE}permissions": ["agentflow:agent:chat"],
        }

    async def build(claims, *, raw_token, request):
        tenant = "another-tenant" if current_state == "tenant_changed" else grant.tenant
        # Mirror the verified principal owner's context binding so a missing restoration sends the subsequent
        # grant lookup to an unprovisioned foreign tenant and fails this security regression.
        set_current_tenant(tenant)
        return authenticated_principal_fixture(user_id=claims["sub"], tenant_name=tenant)

    monkeypatch.setattr(upstream, "_auth0_transport", httpx.MockTransport(auth0))
    monkeypatch.setattr(auth0_middleware, "verify_token_for_request", verify)
    monkeypatch.setattr(auth0_middleware, "_build_user_principal", build)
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
