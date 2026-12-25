"""Artifact restore retains current ownership/assignments and commits source, history, and audit together."""

import asyncio
import json
from uuid import UUID, uuid4

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import event, select, text

from agentflow_core.app.api_errors import ApiError, api_error_handler
from agentflow_core.app.endpoints import artifact_type_versions as versions, artifact_types as types
from agentflow_core.bootstrap.tenant_bootstrap import bootstrap_tenant
from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import AdminAuditEvent, ArtifactDefinitionVersion
from agentflow_core.models.agent_models import AgentConfig
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def artifact_history_api(processing_tenant):
    db = await get_database()
    await bootstrap_tenant(db)
    owner = authenticated_principal_fixture(
        user_id=canonical_test_user_id("artifact-history-owner"),
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
    )
    actor = [owner]
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(types.router, prefix="/api/v1")
    app.include_router(versions.router, prefix="/api/v1")
    app.dependency_overrides[types.get_current_user] = lambda: actor[0]
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        yield client, owner, actor


async def create(client, **fields):
    response = await client.post(
        "/api/v1/artifact-types",
        json={
            "name": "history_" + uuid4().hex[:12],
            "description": "Original contract",
            "label": "History",
            "body": "Emit <history>original</history>.",
            **fields,
        },
    )
    assert response.status_code == 201, response.text
    assert response.json()["revision"] == 1
    return response.json()


async def test_artifact_restore_retains_assignments_availability_and_physical_contract(artifact_history_api):
    client, owner, actor = artifact_history_api
    db = await get_database()
    agent_id = str(uuid4())
    await AgentCatalogStore(db).create_agent(
        AgentConfig(id=agent_id, name="ArtifactHistory" + uuid4().hex, is_system_agent=False)
    )
    created = await create(client, agent_ids=[agent_id])
    path = f"/api/v1/artifact-types/{created['id']}"
    changed = await client.patch(
        path,
        json={
            "expected_revision": 1,
            "body": "Emit <history>changed</history>.",
            "label": "Changed",
            "available": False,
            "summarizer_name": "draft_email",
        },
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["revision"] == 2
    before = await client.get(path + "/versions/1")
    assert before.status_code == 200, before.text
    assert before.json()["definition"]["body"] == created["body"]
    assert "available" not in before.json()["definition"]
    comparison = await client.get(path + "/versions/1/comparison")
    assert comparison.status_code == 200
    assert {change["field"] for change in comparison.json()["changes"]} == {"body", "label", "summarizer_name"}
    stale = await client.post(path + "/versions/1/restore", json={"expected_revision": 1})
    assert stale.status_code == 409
    assert stale.json()["code"] == "artifact_type_revision_conflict"
    restored = await client.post(path + "/versions/1/restore", json={"expected_revision": 2})
    assert restored.status_code == 200, restored.text
    final = restored.json()
    assert (final["revision"], final["body"], final["label"], final["summarizer_name"], final["available"]) == (
        3,
        created["body"],
        "History",
        None,
        False,
    )
    assert [a["id"] for a in final["agents"]] == [agent_id]
    assert final["owner_scope"] == created["owner_scope"]
    history = await client.get(path + "/versions?limit=1")
    assert [r["revision"] for r in history.json()] == [2]
    older = await client.get(path + "/versions?before_revision=2")
    assert [r["revision"] for r in older.json()] == [1]
    async with db.async_session_factory() as session:
        audit = await session.scalar(
            select(AdminAuditEvent).where(
                AdminAuditEvent.resource_id == created["id"], AdminAuditEvent.action == "artifact_type.restore"
            )
        )
        assert audit.after["restored_from_revision"] == 1
        assert audit.after["revision"] == 3
        assert created["body"] not in json.dumps({"before": audit.before, "after": audit.after})
    actor[0] = authenticated_principal_fixture(
        user_id=canonical_test_user_id("artifact-history-member"), tenant_name=owner.tenant_name, token_scopes=()
    )
    denied = await client.get(path + "/versions/1")
    assert denied.status_code == 403


async def test_artifact_restore_audit_rollback_and_concurrent_retry_have_one_winner(artifact_history_api):
    client, _owner, _actor = artifact_history_api
    db = await get_database()
    created = await create(client)
    path = f"/api/v1/artifact-types/{created['id']}"
    response = await client.patch(path, json={"expected_revision": 1, "body": "Emit <history>second</history>."})
    assert response.status_code == 200, response.text
    engine = db.engine.sync_engine

    def reject_audit(_connection, _cursor, statement, _params, _context, _many):
        if statement.lstrip().upper().startswith("INSERT INTO ADMIN_AUDIT_EVENTS"):
            raise RuntimeError("isolated audit unavailable")

    event.listen(engine, "before_cursor_execute", reject_audit)
    try:
        with pytest.raises(RuntimeError, match="isolated audit unavailable"):
            await client.post(path + "/versions/1/restore", json={"expected_revision": 2})
    finally:
        event.remove(engine, "before_cursor_execute", reject_audit)
    current = await client.get(path)
    assert current.json()["revision"] == 2
    async with db.async_session_factory() as session:
        rows = (
            await session.scalars(
                select(ArtifactDefinitionVersion.revision)
                .where(ArtifactDefinitionVersion.artifact_type_id == UUID(created["id"]))
                .order_by(ArtifactDefinitionVersion.revision)
            )
        ).all()
        assert rows == [1]
    results = await asyncio.gather(
        *(client.post(path + "/versions/1/restore", json={"expected_revision": 2}) for _ in range(2))
    )
    assert sorted(r.status_code for r in results) == [200, 409]
    loser = next(r for r in results if r.status_code == 409)
    assert loser.json()["details"]["current_revision"] == 3
    assert (await client.get(path)).json()["revision"] == 3


async def test_mdx_restore_preserves_renderer_identity_and_saved_contract(artifact_history_api):
    client, _owner, _actor = artifact_history_api
    mdx = await create(
        client,
        body=None,
        mdx_source='@surface summary catalog=basic\n@root\n<Text id="root">{{/title}}</Text>',
        example_data={"title": "Original"},
    )
    path = f"/api/v1/artifact-types/{mdx['id']}"
    response = await client.patch(
        path, json={"expected_revision": 1, "label": "Changed", "example_data": {"title": "Changed"}}
    )
    assert response.status_code == 200, response.text
    restored = await client.post(path + "/versions/1/restore", json={"expected_revision": 2})
    assert restored.status_code == 200, restored.text
    for field in ("mdx_source", "example_data", "body", "supports_streaming"):
        assert restored.json()[field] == mdx[field]


async def test_artifact_history_upgrade_is_metadata_only_and_retains_populated_source(
    artifact_history_api, monkeypatch
):
    import importlib

    from alembic.migration import MigrationContext
    from alembic.operations import Operations

    migration = importlib.import_module("agentflow_core.migrations.versions.0408_artifact_definition_versions")
    db = await get_database()
    schema = "artifact_history_upgrade_" + uuid4().hex
    async with db.engine.connect() as connection:
        transaction = await connection.begin()
        try:
            await connection.execute(text(f'CREATE SCHEMA "{schema}"'))
            await connection.execute(
                text(f'CREATE TABLE "{schema}".artifacts (id uuid PRIMARY KEY, body text NOT NULL)')
            )
            await connection.execute(
                text(
                    f'INSERT INTO "{schema}".artifacts '
                    "SELECT md5(i::text)::uuid, repeat(i::text, 1000) FROM generate_series(1,1000) i"
                )
            )
            await connection.execute(text(f'SET LOCAL search_path TO "{schema}", public'))
            old_source = (await connection.execute(text("SELECT id, body FROM artifacts ORDER BY id"))).all()
            old_file = await connection.scalar(text("SELECT pg_relation_filenode('artifacts'::regclass)"))

            def upgrade(sync_connection):
                monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(sync_connection)))
                migration.upgrade()

            await connection.run_sync(upgrade)
            assert (await connection.execute(text("SELECT id, body FROM artifacts ORDER BY id"))).all() == old_source
            assert await connection.scalar(text("SELECT pg_relation_filenode('artifacts'::regclass)")) == old_file
            assert await connection.scalar(text("SELECT count(*) FROM artifacts WHERE revision=1")) == 1000
            await connection.execute(
                text(
                    "INSERT INTO artifact_definition_versions (artifact_type_id, revision, document) "
                    "SELECT id, 1, '{}'::jsonb FROM artifacts LIMIT 1"
                )
            )

            def downgrade(sync_connection):
                monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(sync_connection)))
                with pytest.raises(RuntimeError, match="populated artifact history"):
                    migration.downgrade()

            await connection.run_sync(downgrade)
            assert await connection.scalar(text("SELECT count(*) FROM artifact_definition_versions")) == 1
        finally:
            await transaction.rollback()


async def test_programmatic_authored_upsert_retains_history_without_inventing_idempotent_revisions(
    artifact_history_api,
):
    client, _owner, _actor = artifact_history_api
    created = await create(client)
    db = await get_database()
    fields = {
        key: created[key]
        for key in (
            "name",
            "description",
            "body",
            "label",
            "icon",
            "default_status",
            "in_progress_status",
            "actions",
            "requires_review",
            "review_resolves_on",
            "supports_streaming",
            "display_mode",
            "summarizer_name",
            "mdx_source",
            "example_data",
        )
    }
    fields["body"] = "Emit <history>programmatic replacement</history>."
    first = await ContentCatalogStore(db).upsert_db_artifact(id=created["id"], **fields)
    assert first["revision"] == 2
    second = await ContentCatalogStore(db).upsert_db_artifact(id=created["id"], **fields)
    assert second["revision"] == 2
    old = await client.get(f"/api/v1/artifact-types/{created['id']}/versions/1")
    assert old.status_code == 200, old.text
    assert old.json()["definition"]["body"] == created["body"]
    async with db.async_session_factory() as session:
        versions = (
            await session.scalars(
                select(ArtifactDefinitionVersion).where(
                    ArtifactDefinitionVersion.artifact_type_id == UUID(created["id"])
                )
            )
        ).all()
        assert len(versions) == 1
        assert versions[0].superseded_by_user_id is None
