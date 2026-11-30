"""Credential writes are atomic; extension-owned native installs retain honest intent/outcome evidence."""

import json
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from framework.database.connection import get_database
from framework.database.migration_models import Agent
from framework.integrations import manifests
from framework.integrations.manifests import IntegrationManifest
from framework.integrations.native_provisioners import (
    NativeIntegrationAvailability,
    NativeIntegrationInstallResult,
    NativeIntegrationProvisionerRegistry,
    NativeIntegrationState,
    NativeIntegrationTestResult,
    NativeProvisioningState,
)
from framework.integrations.native_provisioning import (
    NativeIntegrationAuditUnavailable,
    NativeIntegrationInstallUnconfirmed,
    NativeIntegrationProvisioningService,
)
from framework.services import tenant_external_api_key_service as credentials
from framework.utils.encryption import EncryptionService
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_first_party_credentials_roll_back_with_audit_and_keep_secrets_out(processing_tenant, monkeypatch):
    db = await get_database()
    monkeypatch.setenv("ENCRYPTION_KEY", "ef" * 32)
    keys = credentials.TenantExternalApiKeyService()
    keys._encryption = EncryptionService()
    principal = authenticated_principal_fixture(user_id="credential-owner", tenant_name=processing_tenant)
    args = {
        "tenant_id": processing_tenant,
        "integration_id": "perplexity",
        "user_id": principal.user_id,
        "audit_principal": principal,
    }
    refuse = True

    def fail_audit(_conn, _cursor, sql, *_):
        if refuse and "INSERT INTO admin_audit_events" in sql:
            raise RuntimeError("Audit unavailable")

    event.listen(db.engine.sync_engine, "before_cursor_execute", fail_audit)
    try:
        with pytest.raises(RuntimeError, match="Audit unavailable"):
            await keys.save_integration_credentials(**args, credentials={"api_key": "first-party-original-secret"})
        assert (
            await keys.resolve_stored_credential(
                tenant_id=processing_tenant, integration_id="perplexity", field_id="api_key"
            )
            is None
        )
        refuse = False
        await keys.save_integration_credentials(**args, credentials={"api_key": "first-party-original-secret"})
        refuse = True
        with pytest.raises(RuntimeError, match="Audit unavailable"):
            await keys.save_integration_credentials(**args, credentials={"api_key": "first-party-replacement-secret"})
        with pytest.raises(RuntimeError, match="Audit unavailable"):
            await keys.delete_integration(**args)
        assert (
            await keys.resolve_stored_credential(
                tenant_id=processing_tenant, integration_id="perplexity", field_id="api_key"
            )
            == "first-party-original-secret"
        )
        refuse = False
        await keys.save_integration_credentials(**args, credentials={"api_key": "first-party-replacement-secret"})
        assert await keys.delete_integration(**args)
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
        with pytest.raises(ValueError, match="does not match"):
            await keys.save_integration_credentials(
                **{**args, "tenant_id": "another-tenant"}, credentials={"api_key": "rejected"}
            )
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", fail_audit)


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
