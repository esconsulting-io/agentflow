"""Always-on readers protect ownership before and after operator activation."""

import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from agentflow_core.artifacts.catalog import get_artifact
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.catalog_ownership import CatalogOwnershipInactive, catalog_owners
from agentflow_core.context.tool_context import set_auth_principal
from agentflow_core.skills.skill import get_skill_by_id
from tests.fixtures.catalog_ownership import active_catalog_owner_writes  # noqa: F401
from tests.fixtures.principals import authenticated_principal_fixture
from tests.integration import test_scoped_custom_artifact_creation as scoped_tests

scoped_draft = scoped_tests.scoped_draft
_create_scoped_catalog_resource = scoped_tests._create_scoped_catalog_resource

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("kind", ["artifact", "skill"])
@pytest.mark.parametrize("receipt", ["valid", "conflicting", "malformed", "stored-malformed"])
@pytest.mark.usefixtures("active_catalog_owner_writes")
async def test_preclassification_receipts_never_become_tenant_wide(scoped_draft, processing_tenant, kind, receipt):
    db, resource_id, path = await _create_scoped_catalog_resource(scoped_draft, kind)
    table = "artifacts" if kind == "artifact" else "skills"
    async with db.async_session_factory() as session, session.begin():
        if receipt == "stored-malformed":
            await session.execute(
                text(f"UPDATE {table} SET owner_scope=CAST(:owner AS jsonb) WHERE id=CAST(:id AS uuid)"),
                {"id": resource_id, "owner": json.dumps({"provider": "\t", "scope_type": "hq", "scope_id": "one"})},
            )
            assert (
                await session.execute(
                    text(
                        "SELECT convalidated FROM pg_constraint WHERE conname=:name "
                        "AND conrelid=CAST(:table AS regclass)"
                    ),
                    {"name": f"ck_{table}_owner_scope", "table": table},
                )
            ).scalar_one() is True
        else:
            await session.execute(
                text(f"UPDATE {table} SET owner_scope=NULL WHERE id=CAST(:id AS uuid)"), {"id": resource_id}
            )
        if receipt not in {"valid", "stored-malformed"}:
            value = '"other-owner"' if receipt == "conflicting" else "null"
            await session.execute(
                text(
                    "UPDATE scoped_resource_bindings SET binding_document=jsonb_set(binding_document, "
                    "'{scoped_creation_scope_id}', CAST(:value AS jsonb)) WHERE resource_id=:id AND scope_id=:root"
                ),
                {"value": value, "id": resource_id, "root": path[0].scope_id},
            )
    async with db.async_session_factory() as session:
        catalog_kind = "artifact_type" if kind == "artifact" else "skill"
        assert await catalog_owners(session, catalog_kind, []) == {}
        owners = await catalog_owners(session, catalog_kind, [resource_id, resource_id, str(uuid4())])
        assert owners == ({resource_id: path[-1]} if receipt == "valid" else {})
        with pytest.raises(DBAPIError):
            async with session.begin_nested():
                await catalog_owners(session, catalog_kind, ["not-a-uuid"])
    get = (
        get_artifact
        if kind == "artifact"
        else (lambda db, resource_id: get_skill_by_id(db, UUID(resource_id), include_unavailable=False))
    )
    try:
        for selected, readable in [(path[:1], False), (path, receipt == "valid")]:
            set_auth_principal(
                authenticated_principal_fixture(
                    user_id="catalog-reader",
                    tenant_name=processing_tenant,
                    runtime_provider="external",
                    runtime_scope_path=tuple(
                        {"provider": r.provider, "scopeType": r.scope_type, "scopeId": r.scope_id} for r in selected
                    ),
                )
            )
            found = await get(db, resource_id)
            assert (found is not None) is readable
            if readable:
                assert found.owner_scope == path[-1]
    finally:
        async with db.async_session_factory() as session, session.begin():
            if receipt == "stored-malformed":
                await session.execute(
                    text(f"UPDATE {table} SET owner_scope=CAST(:owner AS jsonb) WHERE id=CAST(:id AS uuid)"),
                    {"owner": json.dumps(path[-1].model_dump()), "id": resource_id},
                )
            await session.execute(
                text(
                    "UPDATE scoped_resource_bindings SET binding_document=jsonb_set(binding_document, "
                    "'{scoped_creation_scope_id}', to_jsonb(CAST(:owner AS text))) WHERE resource_id=:id"
                ),
                {"owner": path[-1].scope_id, "id": resource_id},
            )


@pytest.mark.parametrize("kind", ["artifact", "skill"])
@pytest.mark.parametrize("operation", ["delete", "overwrite", "clear"])
@pytest.mark.usefixtures("active_catalog_owner_writes")
async def test_unclassified_receipts_cannot_be_reset_before_activation(
    scoped_draft, processing_tenant, kind, operation
):
    from agentflow_core.catalog_authoring.catalog_ownership_activation import (
        change_catalog_ownership_activation,
    )
    from agentflow_core.scoping.scoped_resource_binding_service import ScopedResourceBindingService

    db, resource_id, path = await _create_scoped_catalog_resource(scoped_draft, kind)
    table, resource_type = ("artifacts", "artifact_type") if kind == "artifact" else ("skills", "skill")
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            text(f"UPDATE {table} SET owner_scope=NULL WHERE id=CAST(:id AS uuid)"), {"id": resource_id}
        )
        revision = (
            await session.execute(text("SELECT revision FROM catalog_ownership_activation WHERE id=1"))
        ).scalar_one()
        await change_catalog_ownership_activation(
            session, tenant=processing_tenant, expected_revision=revision, deactivate=True, apply=True
        )

    async def database():
        return db

    service = ScopedResourceBindingService(database_provider=database)
    before = await service.list_bindings(resource_type=resource_type, resource_id=resource_id)

    async def reset():
        for ref in path:
            args = {
                "provider": ref.provider,
                "scope_type": ref.scope_type,
                "scope_id": ref.scope_id,
                "resource_type": resource_type,
            }
            if operation == "clear":
                await service.clear_scope_bindings(**args)
            elif operation == "delete":
                await service.delete_binding(**args, resource_id=resource_id)
            else:
                await service.upsert_binding(**args, resource_id=resource_id, binding_document={"enabled": True})

    blocked = False
    try:
        await reset()
    except CatalogOwnershipInactive:
        blocked = True
    set_auth_principal(
        authenticated_principal_fixture(
            user_id="catalog-reader",
            tenant_name=processing_tenant,
            runtime_provider="external",
            runtime_scope_path=(
                {"provider": path[0].provider, "scopeType": path[0].scope_type, "scopeId": path[0].scope_id},
            ),
        )
    )
    get = (
        get_artifact
        if kind == "artifact"
        else (lambda db, resource_id: get_skill_by_id(db, UUID(resource_id), include_unavailable=False))
    )
    assert await get(db, resource_id) is None
    assert blocked is True
    assert await service.list_bindings(resource_type=resource_type, resource_id=resource_id) == before

    # Once the operator persists durable ownership, ordinary availability reset
    # is safe again even when every creation receipt is removed.
    import hashlib
    import json

    from tests.fixtures.catalog_ownership import drain_receipt

    raw = json.dumps(drain_receipt(processing_tenant)).encode()
    digest = hashlib.sha256(raw).hexdigest()
    async with db.async_session_factory() as session, session.begin():
        revision = (
            await session.execute(text("SELECT revision FROM catalog_ownership_activation WHERE id=1"))
        ).scalar_one()
        await change_catalog_ownership_activation(
            session,
            tenant=processing_tenant,
            expected_revision=revision,
            receipt_raw=raw,
            receipt_sha256=digest,
            apply=True,
        )
    await reset()
    assert await get(db, resource_id) is None
    async with db.async_session_factory() as session:
        owner = (
            await session.execute(
                text(f"SELECT owner_scope FROM {table} WHERE id=CAST(:id AS uuid)"), {"id": resource_id}
            )
        ).scalar_one()
        assert owner == path[-1].model_dump()


@pytest.mark.parametrize("size", [1, 25])
async def test_receipt_guard_clear_is_bounded_and_never_mutates(processing_tenant, size):
    from sqlalchemy import event

    from agentflow_core.catalog_authoring.catalog_ownership_activation import (
        change_catalog_ownership_activation,
    )
    from agentflow_core.database.connection import get_database
    from agentflow_core.scoping.resource_binding_writes import upsert_scoped_resource_binding_in_session
    from agentflow_core.scoping.scoped_resource_binding_service import ScopedResourceBindingService

    db = await get_database()
    leaf = uuid4().hex
    rows = [
        await ContentCatalogStore(db).create_db_artifact(
            name=f"pending_{uuid4().hex}",
            label="Fictional brief",
            description="Fictional notes",
            body="Use facts.",
            available=True,
            created_by_user_id="guard-probe",
        )
        for _ in range(size)
    ]
    async with db.async_session_factory() as session, session.begin():
        revision = (
            await session.execute(text("SELECT revision FROM catalog_ownership_activation WHERE id=1"))
        ).scalar_one()
        await change_catalog_ownership_activation(
            session, tenant=processing_tenant, expected_revision=revision, deactivate=True, apply=True
        )
        for row in rows:
            await upsert_scoped_resource_binding_in_session(
                session,
                provider="external",
                scope_type="hq",
                scope_id=leaf,
                resource_type="artifact_type",
                resource_id=row["id"],
                binding_action="add",
                binding_document={
                    "scoped_creation": True,
                    "scoped_creation_scope_type": "hq",
                    "scoped_creation_scope_id": leaf,
                    "enabled": True,
                },
            )

    async def database():
        return db

    service = ScopedResourceBindingService(database_provider=database)
    queries = []

    def query(_conn, _cursor, statement, *_args):
        queries.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", query)
    try:
        with pytest.raises(CatalogOwnershipInactive, match="Scoped resource saving is not activated"):
            await service.clear_scope_bindings(provider="external", scope_type="hq", scope_id=leaf)
        assert len(queries) == 1
        assert all(statement.lstrip().startswith("SELECT") for statement in queries)
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", query)
    assert len(await service.list_bindings(provider="external", scope_type="hq", scope_id=leaf)) == size
