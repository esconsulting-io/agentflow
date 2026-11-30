"""Custom API definitions, tools and credentials commit only with content-free audit evidence."""

import asyncio
import json
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from framework.database.connection import get_database
from framework.integrations import custom_api_service as custom
from framework.integrations.custom_api_models import custom_api_storage_integration_id
from framework.services import tenant_external_api_key_service as credentials
from framework.utils.encryption import EncryptionService
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_custom_api_lifecycle_audit_rollback_credentials_and_concurrent_revision(processing_tenant, monkeypatch):
    db = await get_database()
    monkeypatch.setenv("ENCRYPTION_KEY", "cd" * 32)
    keys = credentials.TenantExternalApiKeyService()
    keys._encryption = EncryptionService()
    monkeypatch.setattr(custom, "get_tenant_external_api_key_service", lambda: keys)
    service = custom.CustomApiIntegrationService()
    owner = authenticated_principal_fixture(
        user_id="custom-audit-owner", principal_type="machine", tenant_name=processing_tenant
    ).user_id
    args = {"tenant_id": processing_tenant, "user_id": owner, "actor_principal_kind": "service"}
    create = dict(
        **args,
        slug="audit_" + uuid4().hex,
        display_name="Private name",
        description="Private description",
        base_url="https://api.example.com",
        auth_type="api_key",
        auth_header_name="X-Key",
        api_key="private-key-original",
        operations=[],
        agent_ids=[],
    )
    refusing = False

    def refuse_audit(_conn, _cursor, sql, *_):
        if refusing and "INSERT INTO admin_audit_events" in sql:
            raise RuntimeError("Audit store unavailable")

    event.listen(db.engine.sync_engine, "before_cursor_execute", refuse_audit)
    try:
        refusing = True
        with pytest.raises(RuntimeError, match="Audit store unavailable"):
            await service.create_integration(**create)
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(
                    text("SELECT count(*) FROM custom_api_integrations WHERE slug=:slug"), {"slug": create["slug"]}
                )
                == 0
            )
        refusing = False
        created = await service.create_integration(**create)
        target = dict(**args, integration_id=created.id)
        update = dict(
            **target,
            expected_revision=1,
            display_name="Changed private name",
            description="Changed private description",
            base_url="https://api.example.com/v2",
            auth_header_name="X-Key",
        )
        operation = {
            "key": "read_record",
            "description": "Read a record",
            "method": "GET",
            "path": "/record",
            "parameters": [],
        }
        refusing = True
        for call in [
            lambda: service.update_integration(**update),
            lambda: service.replace_operations(**target, expected_revision=1, operations=[operation], agent_ids=[]),
            lambda: service.save_api_key(**target, api_key="private-key-replacement"),
            lambda: service.delete_integration(**target),
        ]:
            with pytest.raises(RuntimeError, match="Audit store unavailable"):
                await call()
            current = await service.get_integration(processing_tenant, created.id)
            assert current.revision == 1 and current.display_name == "Private name" and current.is_active
            assert current.tool_bindings == ()
            assert (
                await keys.resolve_stored_credential(
                    tenant_id=processing_tenant,
                    integration_id=custom_api_storage_integration_id(created.id),
                    field_id="api_key",
                )
                == "private-key-original"
            )
        refusing = False
        results = await asyncio.gather(
            service.update_integration(**update),
            service.update_integration(**{**update, "display_name": "Concurrent name"}),
            return_exceptions=True,
        )
        assert sum(isinstance(r, custom.CustomApiRevisionConflict) for r in results) == 1
        assert sum(isinstance(r, custom.CustomApiIntegrationRecord) and r.revision == 2 for r in results) == 1
        replaced = await service.replace_operations(**target, expected_revision=2, operations=[operation], agent_ids=[])
        assert replaced.revision == 3
        await service.save_api_key(**target, api_key="private-key-replacement")
        assert (
            await keys.resolve_stored_credential(
                tenant_id=processing_tenant,
                integration_id=custom_api_storage_integration_id(created.id),
                field_id="api_key",
            )
            == "private-key-replacement"
        )
        assert await service.delete_integration(**target)
        assert await service.get_integration(processing_tenant, created.id) is None
        assert not await service.save_api_key(**target, api_key="private-key-after-deletion")
        async with db.async_session_factory() as session:
            rows = (
                (
                    await session.execute(
                        text(
                            'SELECT action, actor_principal_type, "before", "after" '
                            "FROM admin_audit_events WHERE resource_id=:id ORDER BY created_at,id"
                        ),
                        {"id": created.id},
                    )
                )
                .mappings()
                .all()
            )
            assert [r["action"] for r in rows] == [
                "custom_api.create",
                "custom_api.update",
                "custom_api.operations.replace",
                "custom_api.credentials.replace",
                "custom_api.delete",
            ]
            assert {r["actor_principal_type"] for r in rows} == {"machine"}
            assert rows[2]["before"]["catalog_sha256"] == rows[0]["after"]["catalog_sha256"]
            assert rows[2]["before"]["catalog_sha256"] != rows[2]["after"]["catalog_sha256"]
            assert rows[4]["before"]["catalog_sha256"] == rows[2]["after"]["catalog_sha256"]
            assert rows[4]["before"]["catalog_sha256"] != rows[4]["after"]["catalog_sha256"]
            rendered = json.dumps([dict(r) for r in rows])
            for secret in ("private-key", "Private name", "Private description", "Changed private", "api.example.com"):
                assert secret not in rendered
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", refuse_audit)
