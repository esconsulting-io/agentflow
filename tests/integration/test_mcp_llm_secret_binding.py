"""Populated secret migration, transplant rejection and credential-preserving rollback."""

from dataclasses import replace
import json
from uuid import uuid4

import pytest
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import create_async_engine

from framework.credential_binding import secret_associated_data
from framework.database.connection import tenant_context
from framework.mcp.credentials import (
    McpCredentialRecord,
    decrypt_mcp_credential_payload,
    decrypt_mcp_server_secret,
)
from framework.tenant_models.tenant_llm_service import TenantLLMService
from framework.utils.encryption import get_encryption_service
from tests.integration.test_execution_charge_persistence_postgres import _disposable_database, _run_alembic

pytestmark = [pytest.mark.integration, pytest.mark.database]
PREVIOUS = "0505_drop_retired_tables"
BINDING = "0506_bind_mcp_llm_secrets"
MARKER = "agentflow.encrypted_mcp_credentials.v1"
SERVER_PREFIX = "agentflow.encrypted_mcp_server_secret.v1:"


@pytest.fixture
def secret_binding_cipher(monkeypatch):
    monkeypatch.setenv("ENCRYPTION_KEY", "2" * 64)
    get_encryption_service.cache_clear()
    try:
        yield get_encryption_service()
    finally:
        get_encryption_service.cache_clear()


async def test_populated_secret_cutover_is_atomic_and_reversible(secret_binding_cipher):
    encryption = secret_binding_cipher
    original = encryption.encrypt("synthetic-secret")
    wrapped = {"__type": MARKER, "ciphertext": encryption.encrypt(json.dumps({"secret": "synthetic-secret"}))}
    server_id, credential_id, config_id = (str(uuid4()) for _ in range(3))
    client_key, state_key = "a" * 64, "b" * 64
    async with _disposable_database() as url:
        status, output = await _run_alembic(url, "upgrade", PREVIOUS)
        assert status == 0, output
        tenant = sa.engine.make_url(url).database
        engine = create_async_engine(url.replace("+psycopg", "+asyncpg"))
        try:
            async with engine.begin() as connection:
                await connection.execute(
                    sa.text("""
                    INSERT INTO mcp_servers(id,name,display_name,endpoint_url,auth_type,oauth_client_secret_encrypted)
                    VALUES(:id,'binding','Binding','https://mcp.example.test','oauth',:secret)
                """),
                    {"id": server_id, "secret": SERVER_PREFIX + original},
                )
                await connection.execute(
                    sa.text("""
                    INSERT INTO mcp_credentials(id,server_id,credential_scope,user_id,auth_type,encrypted_payload)
                    VALUES(:id,:server,'user','owner','oauth',CAST(:secret AS jsonb))
                """),
                    {"id": credential_id, "server": server_id, "secret": json.dumps(wrapped)},
                )
                await connection.execute(
                    sa.text("""
                    INSERT INTO mcp_registered_oauth_clients(server_id,client_key,issuer,redirect_uri,encrypted_payload)
                    VALUES(:server,:key,'https://issuer.test','https://app.test/cb',CAST(:secret AS jsonb))
                """),
                    {"server": server_id, "key": client_key, "secret": json.dumps(wrapped)},
                )
                await connection.execute(
                    sa.text("""
                    INSERT INTO oauth_flow_states
                        (state_hash,flow_kind,server_id,user_id,redirect_uri,payload,expires_at)
                    VALUES(:key,'mcp_server',:server,'owner','https://app.test/cb',
                        CAST(:secret AS jsonb),now()+interval '1 hour')
                """),
                    {"key": state_key, "server": server_id, "secret": json.dumps(wrapped)},
                )
                await connection.execute(
                    sa.text("""
                    INSERT INTO llm_configurations
                        (uuid,provider,encrypted_api_key,created_by_user_id,updated_by_user_id)
                    VALUES(:id,'openai',:secret,'owner','owner')
                """),
                    {"id": config_id, "secret": original},
                )
                # Cross the migration page boundary and preserve archived credential rows.
                await connection.execute(
                    sa.text("""INSERT INTO llm_configurations
                        (uuid,provider,encrypted_api_key,created_by_user_id,updated_by_user_id,archived_at)
                        VALUES(:id,'openai',:secret,'owner','owner',now())"""),
                    [{"id": str(uuid4()), "secret": original} for _ in range(201)],
                )
                await connection.execute(
                    sa.text("UPDATE oauth_flow_states SET payload='{}' WHERE state_hash=:key"), {"key": state_key}
                )

            # One unreadable secret stops the cutover and leaves every other secret as it was.
            status, output = await _run_alembic(url, "upgrade", BINDING)
            assert status != 0
            assert "Unexpected encrypted payload in oauth_flow_states" in output
            async with engine.begin() as connection:
                assert set(await connection.scalars(sa.text("SELECT encrypted_api_key FROM llm_configurations"))) == {
                    original
                }
                assert await connection.scalar(sa.text("SELECT version_num FROM alembic_version")) == PREVIOUS
                await connection.execute(
                    sa.text("UPDATE oauth_flow_states SET payload=CAST(:secret AS jsonb) WHERE state_hash=:key"),
                    {"key": state_key, "secret": json.dumps(wrapped)},
                )

            status, output = await _run_alembic(url, "upgrade", BINDING)
            assert status == 0, output
            async with engine.connect() as connection:
                saved_key = await connection.scalar(
                    sa.text("SELECT encrypted_api_key FROM llm_configurations WHERE uuid=:id"), {"id": config_id}
                )
                server_secret = await connection.scalar(
                    sa.text("SELECT oauth_client_secret_encrypted FROM mcp_servers WHERE id=:id"), {"id": server_id}
                )
                saved = await connection.scalar(
                    sa.text("SELECT encrypted_payload FROM mcp_credentials WHERE id=:id"), {"id": credential_id}
                )
                registered = await connection.scalar(
                    sa.text("SELECT encrypted_payload FROM mcp_registered_oauth_clients WHERE server_id=:id"),
                    {"id": server_id},
                )
                flow = await connection.scalar(
                    sa.text("SELECT payload FROM oauth_flow_states WHERE state_hash=:key"), {"key": state_key}
                )
            async with engine.connect() as connection:
                configurations = (
                    (
                        await connection.execute(
                            sa.text("SELECT uuid, provider, encrypted_api_key FROM llm_configurations")
                        )
                    )
                    .mappings()
                    .all()
                )
            assert len(configurations) == 202
            async with tenant_context(tenant):
                assert decrypt_mcp_server_secret(server_secret, server_id=server_id) == "synthetic-secret"
                llm = TenantLLMService()
                for config in configurations:
                    assert (
                        llm._decrypt_tenant_api_key(
                            tenant, config["provider"], config["uuid"], config["encrypted_api_key"]
                        )
                        == "synthetic-secret"
                    )
                assert llm._decrypt_tenant_api_key(tenant, "openai", config_id, saved_key) == "synthetic-secret"
                assert llm._decrypt_tenant_api_key(tenant, "openai", str(uuid4()), saved_key) is None
                assert llm._decrypt_tenant_api_key(tenant, "anthropic", config_id, saved_key) is None
                for payload, domain, identity in (
                    (saved, "mcp_credential", (server_id, "user", "owner", "oauth")),
                    (registered, "mcp_registration", (server_id, client_key)),
                    (flow, "mcp_flow", (state_key, server_id, "owner")),
                ):
                    aad = secret_associated_data(domain, *identity)
                    assert decrypt_mcp_credential_payload(payload, associated_data=aad) == {
                        "secret": "synthetic-secret"
                    }
                    with pytest.raises(ValueError, match="Decryption failed: invalid or tampered data"):
                        encryption.decrypt(payload["ciphertext"])
                    with pytest.raises(ValueError, match="Decryption failed: invalid or tampered data"):
                        encryption.decrypt(
                            payload["ciphertext"],
                            associated_data=secret_associated_data(domain, "other", *identity[1:]),
                        )
                with pytest.raises(ValueError, match="Decryption failed: invalid or tampered data"):
                    decrypt_mcp_server_secret(server_secret, server_id=str(uuid4()))
            async with tenant_context("other-tenant"):
                with pytest.raises(ValueError, match="Decryption failed: invalid or tampered data"):
                    decrypt_mcp_server_secret(server_secret, server_id=server_id)
                assert (
                    TenantLLMService()._decrypt_tenant_api_key("other-tenant", "openai", config_id, saved_key) is None
                )

            status, output = await _run_alembic(url, "downgrade", PREVIOUS)
            assert status == 0, output
            async with engine.connect() as connection:
                rolled = await connection.scalar(
                    sa.text("SELECT encrypted_api_key FROM llm_configurations WHERE uuid=:id"), {"id": config_id}
                )
                assert encryption.decrypt(rolled) == "synthetic-secret"
                for table, column in (
                    ("mcp_credentials", "encrypted_payload"),
                    ("mcp_registered_oauth_clients", "encrypted_payload"),
                    ("oauth_flow_states", "payload"),
                ):
                    payload = await connection.scalar(sa.text(f"SELECT {column} FROM {table}"))
                    assert json.loads(encryption.decrypt(payload["ciphertext"])) == {"secret": "synthetic-secret"}
                rolled_server = await connection.scalar(
                    sa.text("SELECT oauth_client_secret_encrypted FROM mcp_servers")
                )
                assert encryption.decrypt(rolled_server[len(SERVER_PREFIX) :]) == "synthetic-secret"
            status, output = await _run_alembic(url, "upgrade", BINDING)
            assert status == 0, output
        finally:
            await engine.dispose()


@pytest.mark.usefixtures("secret_binding_cipher")
async def test_runtime_credential_owner_and_upsert_binding(processing_tenant):
    from framework.mcp.service import McpService

    server = await McpService.create_server(
        name="bound-secret",
        display_name="Bound secret",
        endpoint_url="https://mcp.example.test",
        auth_type="static_headers",
    )
    payload = {"headers": {"Authorization": "Bearer synthetic"}}
    first = await McpService.upsert_credential(
        server_id=server.id, credential_scope="tenant", user_id=None, auth_type="static_headers", payload=payload
    )
    second = await McpService.upsert_credential(
        server_id=server.id, credential_scope="tenant", user_id=None, auth_type="static_headers", payload=payload
    )
    assert second.id == first.id
    assert second.plaintext_payload() == payload
    with pytest.raises(ValueError, match="Decryption failed: invalid or tampered data"):
        replace(second, server_id=str(uuid4())).plaintext_payload()
    # Validate user ownership independently of catalog policy.
    from framework.mcp.credentials import encrypt_mcp_credential_payload

    encrypted = encrypt_mcp_credential_payload(
        payload, associated_data=secret_associated_data("mcp_credential", server.id, "user", "owner", "oauth")
    )
    user = McpCredentialRecord(
        id=str(uuid4()),
        server_id=server.id,
        credential_scope="user",
        user_id="owner",
        auth_type="oauth",
        encrypted_payload=encrypted,
        status="active",
    )
    assert user.plaintext_payload() == payload
    with pytest.raises(ValueError, match="Decryption failed: invalid or tampered data"):
        replace(user, user_id="other-owner").plaintext_payload()


async def test_pending_oauth_exchange_survives_secret_cutover_without_reviving_stale_setup(
    secret_binding_cipher, monkeypatch
):
    """Ciphertext changes preserve live consent, but must never authorize superseded client setup."""
    import httpx2 as httpx

    from framework.mcp import oauth_flow
    from framework.mcp.service import McpService
    from framework.oauth.flow_states import state_hash

    encryption = secret_binding_cipher
    old_secret = SERVER_PREFIX + encryption.encrypt("synthetic-client-secret")
    issuer = "https://oauth.example.test"
    redirect = "https://app.example.test/callback"
    resource = "https://mcp.example.test"
    # Each server has one pending consent for each of the two cutovers below. The stale server's consents were given
    # to a client it no longer uses.
    servers = {setup: str(uuid4()) for setup in ("live", "stale")}
    states = {(setup, cutover): "cutover-" + uuid4().hex for setup in servers for cutover in range(2)}
    token_calls = []

    async def allowed_url(url):
        assert url == issuer + "/token"
        return url

    def token_endpoint(request):
        assert str(request.url) == issuer + "/token"
        assert b"synthetic-client-secret" in request.content
        token_calls.append(request)
        return httpx.Response(200, json={"access_token": "token-after-cutover", "token_type": "Bearer"})

    monkeypatch.setattr(oauth_flow, "assert_url_fetch_allowed", allowed_url)
    async with _disposable_database() as url:
        status, output = await _run_alembic(url, "upgrade", PREVIOUS)
        assert status == 0, output
        tenant = sa.engine.make_url(url).database
        engine = create_async_engine(url.replace("+psycopg", "+asyncpg"))
        try:
            async with engine.begin() as connection:
                for setup, server_id in servers.items():
                    await connection.execute(
                        sa.text("""INSERT INTO mcp_servers
                            (id,name,display_name,endpoint_url,auth_type,oauth_issuer,oauth_client_id,
                             oauth_scopes,oauth_client_secret_encrypted)
                            VALUES(:id,:name,'Cutover OAuth',:resource,'oauth',:issuer,
                             'client-before-cutover','read',:secret)"""),
                        {
                            "id": server_id,
                            "name": f"cutover-oauth-{setup}",
                            "resource": resource,
                            "issuer": issuer,
                            "secret": old_secret,
                        },
                    )
                    payload = {
                        "code_verifier": "v" * 43,
                        "client_info": {
                            "client_id": "client-before-cutover",
                            "client_secret": "synthetic-client-secret",
                            "redirect_uris": [redirect],
                            "token_endpoint_auth_method": "client_secret_post",
                            "grant_types": ["authorization_code", "refresh_token"],
                            "response_types": ["code"],
                        },
                        "token_endpoint": issuer + "/token",
                        "authorization_server": issuer,
                        "resource": resource,
                        "scopes": "read",
                        "client_setup_fingerprint": oauth_flow.oauth_client_setup_fingerprint(
                            oauth_issuer=issuer,
                            oauth_client_id="superseded-client" if setup == "stale" else "client-before-cutover",
                            oauth_scopes="read",
                            oauth_client_secret_encrypted=old_secret,
                        ),
                    }
                    wrapped = json.dumps({"__type": MARKER, "ciphertext": encryption.encrypt(json.dumps(payload))})
                    await connection.execute(
                        sa.text("""INSERT INTO oauth_flow_states
                            (state_hash,flow_kind,server_id,user_id,redirect_uri,payload,expires_at)
                            VALUES(:state,'mcp_server',:server,'owner',:redirect,
                             CAST(:payload AS jsonb),now()+interval '1 hour')"""),
                        [
                            {
                                "state": state_hash(states[setup, cutover]),
                                "server": server_id,
                                "redirect": redirect,
                                "payload": wrapped,
                            }
                            for cutover in range(2)
                        ],
                    )
            for cutover in range(2):
                if cutover:
                    status, output = await _run_alembic(url, "downgrade", PREVIOUS)
                    assert status == 0, output
                status, output = await _run_alembic(url, "upgrade", BINDING)
                assert status == 0, output
                async with (
                    tenant_context(tenant),
                    httpx.AsyncClient(transport=httpx.MockTransport(token_endpoint)) as client,
                ):

                    async def exchange(setup, cutover=cutover, client=client):
                        return await oauth_flow.exchange_authorization_pending_completion(
                            server=await McpService.get_server(servers[setup]),
                            credential_scope="user",
                            user_id="owner",
                            code="approved-code",
                            state=states[setup, cutover],
                            redirect_uri=redirect,
                            client=client,
                        )

                    with pytest.raises(oauth_flow.McpOauthFlowError, match="client setup changed"):
                        await exchange("stale")
                    assert len(token_calls) == cutover, "a superseded setup never reaches the token endpoint"
                    completed = await exchange("live")
                    assert completed.credential.plaintext_payload()["tokens"]["access_token"] == "token-after-cutover"
                    assert len(token_calls) == cutover + 1
        finally:
            await engine.dispose()
