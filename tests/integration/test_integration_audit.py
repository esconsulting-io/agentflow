"""Credential writes are atomic; extension-owned native installs retain honest intent/outcome evidence."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from agentflow_core.connections.key_provider import get_key_provider
from agentflow_core.connections.store import open_connection_secret, stored_workspace_connection
from agentflow_core.connections.workspace_keys import delete_workspace_api_key, save_workspace_api_key
from agentflow_core.database.connection import get_database, tenant_context
from agentflow_core.database.migration_models import Agent
from agentflow_core.integrations import manifests
from agentflow_core.integrations.native_provisioners import (
    NativeIntegrationAvailability,
    NativeIntegrationInstallResult,
    NativeIntegrationProvisionerRegistry,
    NativeIntegrationState,
    NativeIntegrationTestResult,
    NativeProvisioningState,
)
from agentflow_core.integrations.native_provisioning import (
    NativeIntegrationAuditUnavailable,
    NativeIntegrationInstallUnconfirmed,
    NativeIntegrationProvisioningService,
)
from agentflow_core.provider_catalog.integrations import IntegrationManifest
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_first_party_credentials_roll_back_with_audit_and_keep_secrets_out(processing_tenant, monkeypatch):
    db = await get_database()
    monkeypatch.setenv("ENCRYPTION_KEY", "ef" * 32)
    get_key_provider.cache_clear()
    principal = authenticated_principal_fixture(user_id="credential-owner", tenant_name=processing_tenant)
    refuse = True

    async def save(api_key: str, *, audit_principal=principal) -> None:
        async with tenant_context(processing_tenant), db.async_session_factory() as session:
            await save_workspace_api_key(
                session,
                provider_id="perplexity",
                fields={"api_key": api_key},
                saved_by=audit_principal.user_id,
                audit_principal=audit_principal,
            )
            await session.commit()

    async def delete() -> bool:
        async with tenant_context(processing_tenant), db.async_session_factory() as session:
            deleted = await delete_workspace_api_key(session, provider_id="perplexity", audit_principal=principal)
            await session.commit()
        return deleted

    async def stored_value() -> str | None:
        async with tenant_context(processing_tenant), db.async_session_factory() as session:
            record = await stored_workspace_connection(session, provider_id="perplexity")
        if record is None:
            return None
        return json.loads(open_connection_secret(record))["fields"]["api_key"]

    def fail_audit(_conn, _cursor, sql, *_):
        if refuse and "INSERT INTO admin_audit_events" in sql:
            raise RuntimeError("Audit unavailable")

    event.listen(db.engine.sync_engine, "before_cursor_execute", fail_audit)
    try:
        with pytest.raises(RuntimeError, match="Audit unavailable"):
            await save("first-party-original-secret")
        assert await stored_value() is None
        refuse = False
        await save("first-party-original-secret")
        refuse = True
        with pytest.raises(RuntimeError, match="Audit unavailable"):
            await save("first-party-replacement-secret")
        with pytest.raises(RuntimeError, match="Audit unavailable"):
            await delete()
        assert await stored_value() == "first-party-original-secret"
        refuse = False
        await save("first-party-replacement-secret")
        assert await delete()
        async with db.async_session_factory() as session:
            rows = (
                (
                    await session.execute(
                        text(
                            'SELECT action, actor_user_id, actor_principal_type, "before", "after" '
                            "FROM admin_audit_events WHERE resource_id='perplexity' ORDER BY created_at,id"
                        )
                    )
                )
                .mappings()
                .all()
            )
        assert [r["action"] for r in rows] == [
            "integration.credentials.replace",
            "integration.credentials.replace",
            "integration.credentials.delete",
        ]
        assert {r["actor_user_id"] for r in rows} == {principal.user_id}
        assert {r["actor_principal_type"] for r in rows} == {"user"}
        rendered = json.dumps([dict(r) for r in rows])
        assert "first-party-" not in rendered and "last_four" not in rendered and "fingerprint" not in rendered
        assert rows[1]["before"] == {"configured": True, "field_ids": ["api_key"]}
        other_tenant = authenticated_principal_fixture(user_id="credential-owner", tenant_name="another-tenant")
        with pytest.raises(ValueError, match="does not match"):
            await save("rejected", audit_principal=other_tenant)
        assert await stored_value() is None
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", fail_audit)
        get_key_provider.cache_clear()


async def test_native_install_intent_precedes_owner_and_unconfirmed_outcomes_preserve_committed_writes(
    processing_tenant, monkeypatch
):
    db = await get_database()
    provider = "audit_native"
    monkeypatch.setitem(
        manifests.INTEGRATION_MANIFESTS,
        provider,
        IntegrationManifest(
            provider_id=provider,
            display_name="Audit native",
            category="test",
            description="Test owner",
            auth_scheme="key_pair",
            credential_mode="managed_key_pair",
            fields=(),
            docs_url=None,
            probe=None,
            capabilities=("test",),
        ),
    )
    state = NativeIntegrationState(
        provider_id=provider,
        availability=NativeIntegrationAvailability(
            configured=True, state="available", source="managed_secret", message="private-native-detail"
        ),
        provisioning=NativeProvisioningState(
            provider_id=provider,
            state="enabled",
            installed=True,
            enabled=True,
            disabled=False,
            tool_bindings=(),
            agent_bindings=(),
        ),
    )
    installed = []
    owner_fails = False

    class Owner:
        async def get_state(self, tenant):
            return state

        async def test_connection(self, tenant):
            return NativeIntegrationTestResult(ok=True)

        async def install(self, tenant):
            identifier = "audit_native_" + uuid4().hex
            async with db.async_session_factory() as session, session.begin():
                session.add(Agent(id=identifier, name=identifier, is_system_agent=False))
            installed.append(identifier)
            if owner_fails:
                raise RuntimeError("api_key=private-owner-secret")
            return NativeIntegrationInstallResult(
                provider_id=provider, state=state, provisioned_tool_names=(), provisioned_agent_names=()
            )

    registry = NativeIntegrationProvisionerRegistry()
    registry.register(provider, Owner())
    service = NativeIntegrationProvisioningService(registry)
    principal = authenticated_principal_fixture(
        user_id="native-owner", tenant_name=processing_tenant, principal_type="machine"
    )
    refuse_phase = None

    def fail_audit(_conn, _cursor, sql, parameters, *_):
        if (
            "INSERT INTO admin_audit_events" in sql
            and refuse_phase
            and f"native_integration.install.{refuse_phase}" in str(parameters)
        ):
            raise RuntimeError("Audit unavailable")

    event.listen(db.engine.sync_engine, "before_cursor_execute", fail_audit)
    try:
        await service.install(provider, processing_tenant, audit_principal=principal)
        refuse_phase = "intent"
        with pytest.raises(NativeIntegrationAuditUnavailable, match="not started"):
            await service.install(provider, processing_tenant, audit_principal=principal)
        assert len(installed) == 1
        refuse_phase = "outcome"
        with pytest.raises(NativeIntegrationInstallUnconfirmed) as uncertain:
            await service.install(provider, processing_tenant, audit_principal=principal)
        assert len(installed) == 2
        refuse_phase = None
        owner_fails = True
        with pytest.raises(NativeIntegrationInstallUnconfirmed) as owner_error:
            await service.install(provider, processing_tenant, audit_principal=principal)
        assert len(installed) == 3
        async with db.async_session_factory() as session:
            assert await session.scalar(text("SELECT count(*) FROM agents WHERE id=ANY(:ids)"), {"ids": installed}) == 3
            rows = (
                (
                    await session.execute(
                        text(
                            'SELECT action, actor_user_id, actor_principal_type, "after" '
                            "FROM admin_audit_events WHERE resource_id=:id ORDER BY created_at,id"
                        ),
                        {"id": provider},
                    )
                )
                .mappings()
                .all()
            )
        assert [r["after"]["status"] for r in rows] == ["started", "completed", "started", "started", "unconfirmed"]
        assert {r["actor_user_id"] for r in rows} == {principal.user_id}
        assert {r["actor_principal_type"] for r in rows} == {"machine"}
        assert rows[2]["after"]["operation_id"] == uncertain.value.operation_id
        assert rows[3]["after"]["operation_id"] == rows[4]["after"]["operation_id"] == owner_error.value.operation_id
        assert rows[4]["after"]["error_type"] == "RuntimeError"
        assert "private-" not in json.dumps([dict(r) for r in rows])
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", fail_audit)
