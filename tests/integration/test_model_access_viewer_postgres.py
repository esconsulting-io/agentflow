"""The viewer API reads saved policy from the verified tenant, without credential I/O."""

from contextlib import asynccontextmanager
import json
from unittest.mock import MagicMock
from uuid import uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
import sqlalchemy as sa

from agentflow_core.app.endpoints import llm
from agentflow_core.database.connection import _tenant_database_registry, get_database, tenant_context
from agentflow_core.database.tenant_provisioning import TenantProvisioner
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService
from tests.component.endpoints.test_model_access_viewer import viewer_principal
from tests.fixtures.session_database import clone_migrated_tenant

pytestmark = [pytest.mark.integration, pytest.mark.database]
_SINGLETON = "00000000-0000-0000-0000-000000000001"
_SAVED = {
    "mode": "byo",
    "enabled_models": ["old-provider/retired-chat", "openai/gpt-5.4"],
    "enabled_embedding_models": ["old-provider/retired-embedding"],
    "disabled_providers": ["retired-provider", "openai"],
}


@asynccontextmanager
async def owned_databases():
    provisioner = TenantProvisioner()
    created = []
    try:
        for _ in range(2):
            tenant = "model-viewer-test-" + uuid4().hex[:12]
            await clone_migrated_tenant(tenant)
            created.append(tenant)
        yield created
    finally:
        for tenant in reversed(created):
            entry = _tenant_database_registry.detach_for_testing(tenant)
            if entry is not None:
                await entry.close()
            result = await provisioner.deprovision_tenant(tenant, force=True, deprovision_s3_bucket=False)
            assert result.database_dropped


async def store_policy(tenant, saved):
    async with tenant_context(tenant):
        db = await get_database()
        async with db.async_session_factory() as session:
            await session.execute(
                sa.text(
                    "INSERT INTO tenant_config "
                    "(id,llm_key_mode,llm_enabled_models,llm_enabled_embedding_models,llm_disabled_providers,"
                    "updated_by_user_id) VALUES (CAST(:id AS uuid),:mode,CAST(:models AS jsonb),"
                    "CAST(:embedding AS jsonb),CAST(:providers AS jsonb),'PRIVATE_AUDIT_CANARY') "
                    "ON CONFLICT(id) DO UPDATE SET llm_key_mode=EXCLUDED.llm_key_mode,"
                    "llm_enabled_models=EXCLUDED.llm_enabled_models,"
                    "llm_enabled_embedding_models=EXCLUDED.llm_enabled_embedding_models,"
                    "llm_disabled_providers=EXCLUDED.llm_disabled_providers"
                ),
                {
                    "id": _SINGLETON,
                    "mode": saved["mode"],
                    "models": json.dumps(saved["enabled_models"]),
                    "embedding": json.dumps(saved["enabled_embedding_models"]),
                    "providers": json.dumps(saved["disabled_providers"]),
                },
            )
            await session.commit()
        return db


async def test_saved_policy_api_is_projected_isolated_and_readonly(monkeypatch, requires_database):
    del requires_database
    service = TenantLLMService()
    forbidden = MagicMock(side_effect=AssertionError("Viewer read reached credential or provider state"))
    monkeypatch.setattr(service, "_get_encryption", forbidden)
    monkeypatch.setattr(service, "get_model_configuration_snapshot", forbidden)
    monkeypatch.setattr(service, "_load_model_policy_inputs", forbidden)
    monkeypatch.setattr(llm, "get_tenant_llm_service", lambda: service)
    app = FastAPI()
    app.include_router(llm.router, prefix="/api/v1")

    async with owned_databases() as (tenant_a, tenant_b):
        db_a = await store_policy(tenant_a, _SAVED)
        saved_b = {"mode": "platform", "enabled_models": [], "enabled_embedding_models": [], "disabled_providers": []}
        db_b = await store_policy(tenant_b, saved_b)
        principal = viewer_principal(tenant_name=tenant_a)
        app.dependency_overrides[llm.get_current_principal] = lambda: principal
        observed = []

        def query(_connection, cursor, statement, _parameters, _context, _many):
            observed.append((statement, tuple(field[0] for field in cursor.description) if cursor.description else ()))

        for db in (db_a, db_b):
            sa.event.listen(db.engine.sync_engine, "after_cursor_execute", query)
        try:
            async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
                # The dependency boundary supplies an already verified principal.
                # Raw selectors must never override it in this endpoint/service.
                async with tenant_context(tenant_a):
                    response = await client.get(
                        "/api/v1/llm/model-access",
                        params={"tenant": tenant_b, "scope_id": tenant_b},
                        headers={"x-agentflow-tenant": tenant_b, "x-agentflow-scope-id": tenant_b},
                    )
                assert response.status_code == 200, response.text
                assert response.json() == {
                    key: sorted(value) if isinstance(value, list) else value for key, value in _SAVED.items()
                }
                assert len(observed) == 1
                assert observed[0][1] == (
                    "llm_key_mode",
                    "llm_enabled_models",
                    "llm_enabled_embedding_models",
                    "llm_disabled_providers",
                )

                observed.clear()
                principal = viewer_principal(tenant_name=tenant_b, token_scopes=("agentflow:admin",))
                async with tenant_context(tenant_b):
                    response = await client.get("/api/v1/llm/model-access")
                assert response.status_code == 200 and response.json() == saved_b
                assert len(observed) == 1  # Empty selections have the same bounded I/O.

                observed.clear()
                async with tenant_context(tenant_a):
                    response = await client.get("/api/v1/llm/model-access")
                assert response.status_code == 503  # Conflicting active tenant fails before DB I/O.
                assert response.json() == {"detail": "Saved model access settings are unavailable."}
                assert observed == []
        finally:
            for db in (db_a, db_b):
                sa.event.remove(db.engine.sync_engine, "after_cursor_execute", query)

        # A durable update is reflected immediately, without stale authorization/config caching.
        saved_b["enabled_models"] = [f"historical/model-{i}" for i in range(150)]
        await store_policy(tenant_b, saved_b)
        async with tenant_context(tenant_b):
            current = await service.get_model_access_settings(tenant_b)
        assert current.enabled_models == tuple(sorted(saved_b["enabled_models"]))

        # Malformed persisted policy and missing rows never invent defaults or echo data.
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            for field, value in [
                ("enabled_models", ["padded "]),
                ("enabled_models", ["duplicate", "duplicate"]),
                ("enabled_models", [7]),
                ("enabled_embedding_models", None),
                ("disabled_providers", {"PRIVATE_SECRET_CANARY": "hidden"}),
            ]:
                await store_policy(tenant_b, {**_SAVED, field: value})
                async with tenant_context(tenant_b):
                    response = await client.get("/api/v1/llm/model-access")
                assert response.status_code == 503
                assert response.json() == {"detail": "Saved model access settings are unavailable."}
            async with tenant_context(tenant_b), db_b.async_session_factory() as session:
                await session.execute(
                    sa.text("DELETE FROM tenant_config WHERE id=CAST(:id AS uuid)"), {"id": _SINGLETON}
                )
                await session.commit()
                response = await client.get("/api/v1/llm/model-access")
            assert response.status_code == 503
            assert response.json() == {"detail": "Saved model access settings are unavailable."}
        forbidden.assert_not_called()
