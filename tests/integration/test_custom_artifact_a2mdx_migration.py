"""Populated semantic definitions migrate without rewriting instance or history data."""

from copy import deepcopy
import importlib
import json
from pathlib import Path
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from app.api_errors import ApiError, api_error_handler
from app.endpoints import artifact_type_versions as versions, artifact_types as types, artifacts
from app.middleware.auth0_middleware import get_current_principal
from framework.artifacts.custom_renderer import CustomArtifactDefinition, validate_custom_artifact_runtime_data
from framework.artifacts.history import artifact_definition_document
from framework.bootstrap.tenant_bootstrap import bootstrap_tenant
from framework.context.tool_context import current_auth_principal
from framework.conversation_management.conversation_service import ConversationService
from framework.database.connection import get_database, tenant_context
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]
MIGRATION = importlib.import_module("migrations.versions.0431_custom_artifact_a2mdx")
FIXTURE = json.loads((Path(__file__).parents[1] / "fixtures/semantic_artifact.json").read_text())


async def upgrade(db, monkeypatch):
    async with db.engine.begin() as connection:

        def run(sync_connection):
            monkeypatch.setattr(MIGRATION, "op", Operations(MigrationContext.configure(sync_connection)))
            MIGRATION.upgrade()

        await connection.run_sync(run)


@pytest.fixture
async def artifact_migration_api(processing_tenant, monkeypatch):
    db = await get_database()
    await bootstrap_tenant(db)
    owner = authenticated_principal_fixture(
        user_id=canonical_test_user_id("semantic-artifact-owner"),
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    for router in (types.router, versions.router, artifacts.router):
        app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[types.get_current_user] = lambda: owner
    app.dependency_overrides[artifacts.get_current_user] = lambda: owner
    app.dependency_overrides[get_current_principal] = lambda: owner

    @app.middleware("http")
    async def identity(request, call_next):
        token = current_auth_principal.set(owner)
        try:
            async with tenant_context(owner.tenant_name):
                return await call_next(request)
        finally:
            current_auth_principal.reset(token)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://test",
        headers={"Authorization": "Bearer local-owned-fixture"},
    ) as client:
        created = await client.post(
            "/api/v1/artifact-types",
            json={
                "name": "semantic_" + uuid4().hex[:12],
                "label": "Semantic parity",
                "description": "All semantic fields",
                "body": "Keep this authored instruction exactly. Emit the declared data fields.",
                "supports_streaming": False,
            },
        )
        assert created.status_code == 201, created.text
        spec = created.json()
        changed = await client.patch(
            f"/api/v1/artifact-types/{spec['id']}", json={"expected_revision": 1, "label": "All field kinds"}
        )
        assert changed.status_code == 200, changed.text
        conversation = await ConversationService.create_conversation(
            owner_user_id=owner.user_id, title="Semantic artifact parity"
        )
        artifact_id = str(uuid4())
        async with db.engine.begin() as connection:
            # This disposable fixture models a populated pre-0431 tenant, never a deployed tenant reset.
            await connection.execute(
                text("ALTER TABLE artifacts DROP CONSTRAINT IF EXISTS ck_artifacts_legacy_renderer_retired")
            )
            await connection.execute(
                text("""
                UPDATE artifacts SET render_spec=CAST(:spec AS jsonb), example_content=CAST(:example AS jsonb)
                WHERE id=CAST(:id AS uuid)
            """),
                {
                    "id": spec["id"],
                    "spec": json.dumps(FIXTURE["render_spec"]),
                    "example": json.dumps(FIXTURE["example_content"]),
                },
            )
            await connection.execute(
                text("""
                INSERT INTO artifact_instances (id, conversation_id, artifact_type, content, state)
                VALUES (:id, :conversation, :type, CAST(:content AS jsonb), jsonb_build_object('kept', true))
            """),
                {
                    "id": artifact_id,
                    "conversation": conversation.id,
                    "type": spec["name"],
                    "content": json.dumps(FIXTURE["content"]),
                },
            )
        yield client, db, owner, app, spec, artifact_id


async def test_populated_conversion_and_real_http_selection_preserve_history_and_data(
    artifact_migration_api, monkeypatch
):
    client, db, _owner, _app, spec, artifact_id = artifact_migration_api
    async with db.engine.connect() as connection:
        before = (
            (await connection.execute(text("SELECT * FROM artifacts WHERE id=CAST(:id AS uuid)"), {"id": spec["id"]}))
            .mappings()
            .one()
        )
        old_history = (
            await connection.execute(
                text(
                    "SELECT document::text FROM artifact_definition_versions WHERE artifact_type_id=CAST(:id AS uuid)"
                ),
                {"id": spec["id"]},
            )
        ).scalar_one()
    # Invalid stored content must fail before any definition/history rewrite.
    async with db.engine.begin() as connection:
        await connection.execute(
            text("""
                INSERT INTO artifacts
                SELECT (jsonb_populate_record(NULL::artifacts, to_jsonb(artifact) ||
                    jsonb_build_object('id', gen_random_uuid(), 'name', 'batch_' || gen_random_uuid(),
                                      'revision', 1))).*
                FROM artifacts AS artifact CROSS JOIN generate_series(1, 100)
                WHERE artifact.id=CAST(:id AS uuid)
            """),
            {"id": spec["id"]},
        )
        await connection.execute(
            text("""
                INSERT INTO artifact_instances
                SELECT (jsonb_populate_record(NULL::artifact_instances, to_jsonb(instance) ||
                    jsonb_build_object('id', gen_random_uuid()::text))).*
                FROM artifact_instances AS instance CROSS JOIN generate_series(1, 100)
                WHERE instance.id=:id
            """),
            {"id": artifact_id},
        )
        await connection.execute(
            text("""
                INSERT INTO artifact_instances
                SELECT (jsonb_populate_record(NULL::artifact_instances, to_jsonb(instance) ||
                    jsonb_build_object('id', 'z-preflight', 'content', instance.content-'summary'))).*
                FROM artifact_instances AS instance WHERE instance.id=:id
            """),
            {"id": artifact_id},
        )
    with pytest.raises(ValueError, match="Stored artifact"):
        await upgrade(db, monkeypatch)
    async with db.engine.begin() as connection:
        unchanged = (
            await connection.execute(
                text("SELECT revision, mdx_source FROM artifacts WHERE id=CAST(:id AS uuid)"), {"id": spec["id"]}
            )
        ).one()
        assert tuple(unchanged) == (2, None)
        await connection.execute(
            text("UPDATE artifact_instances SET content=CAST(:content AS jsonb) WHERE id=:id"),
            {"id": "z-preflight", "content": json.dumps(FIXTURE["content"])},
        )
    async with db.engine.connect() as connection:
        instance_before = (
            await connection.execute(
                text("SELECT content::text, state::text, updated_at FROM artifact_instances WHERE id=:id"),
                {"id": artifact_id},
            )
        ).one()
    await upgrade(db, monkeypatch)
    migrated = await client.get(f"/api/v1/artifact-types/{spec['id']}")
    assert migrated.status_code == 200, migrated.text
    value = migrated.json()
    assert value["revision"] == 3
    assert value["example_data"] == FIXTURE["example_content"]
    assert "Keep this authored instruction exactly." in value["body"]
    source = value["mdx_source"]
    CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": value["example_data"]}
    )
    validate_custom_artifact_runtime_data(value["example_data"], FIXTURE["content"], mdx_source=source)
    async with db.engine.connect() as connection:
        assert (
            await connection.execute(text("SELECT count(*) FROM artifacts WHERE render_spec IS NOT NULL"))
        ).scalar_one() == 0
        assert (
            await connection.execute(text("SELECT count(*) FROM artifacts WHERE name LIKE 'batch_%' AND revision=2"))
        ).scalar_one() == 100
        after_instance = (
            await connection.execute(
                text("SELECT content::text, state::text, updated_at FROM artifact_instances WHERE id=:id"),
                {"id": artifact_id},
            )
        ).one()
        assert tuple(after_instance) == tuple(instance_before)
        histories = (
            (
                await connection.execute(
                    text(
                        "SELECT revision, document, document::text AS raw FROM artifact_definition_versions "
                        "WHERE artifact_type_id=CAST(:id AS uuid) ORDER BY revision"
                    ),
                    {"id": spec["id"]},
                )
            )
            .mappings()
            .all()
        )
        assert histories[0]["raw"] == old_history
        assert histories[1]["document"] == artifact_definition_document(dict(before))
    current = await client.get(f"/api/v1/artifacts/{artifact_id}")
    assert current.status_code == 200, current.text
    assert current.json()["content"] == FIXTURE["content"]
    for updates in (
        {"priority": None},
        {"assignee": "unknown"},
        {"completion": 101},
        {"summary": "   "},
        {"next_steps": []},
    ):
        invalid = await client.patch(
            f"/api/v1/artifacts/{artifact_id}/content", json={"content": {**FIXTURE["content"], **updates}}
        )
        assert invalid.status_code == 400, invalid.text
    for assignee in ("team_b", None):
        content = {**FIXTURE["content"], "assignee": assignee, "priority": "high"}
        saved = await client.patch(f"/api/v1/artifacts/{artifact_id}/content", json={"content": content})
        assert saved.status_code == 200, saved.text
        assert saved.json()["content"] == content
        reloaded = await client.get(f"/api/v1/artifacts/{artifact_id}")
        assert reloaded.json()["content"] == content
    restored = await client.post(
        f"/api/v1/artifact-types/{spec['id']}/versions/2/restore", json={"expected_revision": 3}
    )
    assert restored.status_code == 409, restored.text
    with pytest.raises(RuntimeError, match="downgrade"):
        MIGRATION.downgrade()


def test_frozen_converter_covers_precision_options_and_refuses_oversize_definitions():
    for places in range(5):
        fixture = deepcopy(FIXTURE)
        for field in fixture["render_spec"]["sections"][0]["fields"][:3]:
            field["decimal_places"] = places
        source = MIGRATION.convert_definition(fixture["render_spec"], fixture["example_content"])
        CustomArtifactDefinition.model_validate(
            {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": fixture["example_content"]}
        )
        validate_custom_artifact_runtime_data(fixture["example_content"], fixture["content"], mdx_source=source)
    fixture = deepcopy(FIXTURE)
    field = fixture["render_spec"]["sections"][0]["fields"][0]
    old_key = field["key"]
    field["key"] = "_display_0"
    for key in ("example_content", "content"):
        fixture[key]["_display_0"] = fixture[key].pop(old_key)
    source = MIGRATION.convert_definition(fixture["render_spec"], fixture["example_content"])
    CustomArtifactDefinition.model_validate(
        {"mdx": {"source": source, "catalog_id": "basic"}, "example_data": fixture["example_content"]}
    )
    validate_custom_artifact_runtime_data(fixture["example_content"], fixture["content"], mdx_source=source)
    fixture = deepcopy(FIXTURE)
    fixture["example_content"]["summary"] = "x" * 65537
    with pytest.raises(ValueError, match="64KiB"):
        MIGRATION.convert_definition(fixture["render_spec"], fixture["example_content"])
