"""Catalog writes require valid ownership, never a tenant activation switch."""

from uuid import uuid4

import pytest
from sqlalchemy import event, text

from agentflow_core.app.artifacts.custom_artifact_service import finalize_custom_artifact_draft
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.catalog_ownership import CatalogOwnershipUnavailable
from agentflow_core.database.connection import get_database
from tests.integration import test_scoped_custom_artifact_creation as scoped_tests

scoped_draft = scoped_tests.scoped_draft
pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("route", ["skills", "artifact-types", "draft"])
@pytest.mark.parametrize("scope_type", ["product", "hq", "account"])
async def test_selected_scope_saves_without_activation_and_preserves_ownership(
    scoped_draft, processing_tenant, monkeypatch, route, scope_type
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from agentflow_core.app.api_errors import ApiError, api_error_handler
    from agentflow_core.app.endpoints import artifact_types, catalog_scope, skills
    from agentflow_core.app.middleware.auth import get_current_user
    from agentflow_core.database.migration_models import ArtifactInstance, ArtifactModel, SkillModel
    from agentflow_core.plugins.contracts import ScopeOption, ScopePath, ScopeRef
    from tests.fixtures.principals import authenticated_principal_fixture

    db, create = scoped_draft
    draft_id, _conversation, _label, path = await create(scope_type)
    expected_owner = path[-1].model_dump() if scope_type != "product" else None
    scope_path = ScopePath(segments=tuple(ScopeOption(ref=ref, display_name=ref.scope_type) for ref in path))

    async def selection(*_args, **_kwargs):
        return "external", scope_path

    monkeypatch.setattr(catalog_scope, "resolve_verified_scope_selection", selection)
    principal = authenticated_principal_fixture(
        user_id="scoped-author", tenant_name=processing_tenant, token_scopes=("agentflow:admin",)
    )
    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(skills.router)
    app.include_router(artifact_types.router)
    app.dependency_overrides[get_current_user] = lambda: principal
    if route == "draft":
        resource_id = await finalize_custom_artifact_draft(draft_id, user_id="scoped-author", creation_scope_path=path)
    else:
        body = {"name": f"tenant-{uuid4().hex}", "description": "Tenant summary", "body": "Use tenant facts."}
        if route == "skills":
            body["files"] = {"notes.md": "Tenant support file"}
        else:
            body.update(name=f"tenant_{uuid4().hex}", label="Tenant brief")
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            response = await client.post("/" + route, json=body)
            assert response.status_code == 201, response.text
            resource_id = response.json()["id"]
            detail = await client.get(f"/{route}/{resource_id}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["editable"] is True
            assert detail.json()["owner_scope"] == expected_owner
            selected_ancestors = scope_path.segments[:-1] if scope_type == "account" else scope_path.segments
            scope_path = ScopePath(
                segments=(
                    *selected_ancestors,
                    ScopeOption(
                        ref=ScopeRef(
                            provider="external",
                            scope_type="hq" if scope_type == "product" else "account",
                            scope_id=uuid4().hex,
                        ),
                        display_name="Sibling account" if scope_type == "account" else "Child scope",
                    ),
                )
            )
            inherited = await client.get(f"/{route}/{resource_id}")
            assert inherited.status_code == (404 if scope_type == "account" else 200), inherited.text
            if scope_type != "account":
                assert inherited.json()["editable"] is False
    async with db.async_session_factory() as session:
        row = await session.get(SkillModel if route == "skills" else ArtifactModel, resource_id)
        assert row.owner_scope == expected_owner
        assert row.created_by_user_id == ("scoped-author" if route == "draft" else principal.user_id)
        assert (
            await session.execute(
                text("SELECT count(*) FROM scoped_resource_bindings WHERE resource_id=:id"),
                {"id": str(resource_id)},
            )
        ).scalar_one() == (0 if scope_type == "product" or route == "artifact-types" else 2)
        assert (
            await session.execute(text("SELECT state FROM catalog_ownership_activation WHERE id=1"))
        ).scalar_one() == "inactive"
        if route == "draft":
            draft = await session.get(ArtifactInstance, draft_id)
            assert draft.state["saved_artifact_id"] == str(resource_id)
            assert (
                await finalize_custom_artifact_draft(draft_id, user_id="scoped-author", creation_scope_path=path)
                == resource_id
            )
        elif route == "skills":
            assert (
                await session.execute(
                    text("SELECT content FROM skill_files WHERE skill_id=CAST(:id AS uuid) AND path='notes.md'"),
                    {"id": str(resource_id)},
                )
            ).scalar_one() == "Tenant support file"


@pytest.mark.parametrize("kind", ["skill", "artifact"])
@pytest.mark.parametrize("system", [False, True])
async def test_upsert_preserves_unowned_legacy_and_system_writes(processing_tenant, kind, system):
    db = await get_database()
    resource_id = str(uuid4())
    fields = {
        "id": resource_id,
        "name": f"unowned-upsert-{uuid4().hex}",
        "body": "Use fictional facts.",
        "created_by_user_id": None if system else "legacy-author",
    }
    if kind == "skill":
        fields.update(is_system_skill=system, files={"notes.md": "Fictional support notes"})
        upsert = ContentCatalogStore(db).upsert_db_skill
    else:
        fields.update(label="Fictional brief", icon="document")
        upsert = ContentCatalogStore(db).upsert_db_artifact
    for description in ("Initial unowned definition", "Updated unowned definition"):
        saved = await upsert(**fields, description=description)
        assert saved["id"] == resource_id
        assert saved["description"] == description
    async with db.async_session_factory() as session:
        table = "skills" if kind == "skill" else "artifacts"
        assert (
            await session.execute(
                text(f"SELECT owner_scope FROM {table} WHERE id=CAST(:id AS uuid)"), {"id": resource_id}
            )
        ).scalar_one() is None
        assert (
            await session.execute(text("SELECT state FROM catalog_ownership_activation WHERE id=1"))
        ).scalar_one() == "inactive"


@pytest.mark.parametrize("kind", ["skill", "artifact"])
@pytest.mark.parametrize("ownership", ["conflicting", "malformed"])
async def test_unresolved_owner_upsert_cannot_mutate_definition_or_files(
    scoped_draft, processing_tenant, kind, ownership
):
    db, resource_id, path = await scoped_tests._create_scoped_catalog_resource(scoped_draft, kind)
    get = ContentCatalogStore(db).get_db_skill if kind == "skill" else ContentCatalogStore(db).get_db_artifact
    before = await get(id=resource_id)
    async with db.async_session_factory() as session, session.begin():
        if ownership != "stored":
            table = "skills" if kind == "skill" else "artifacts"
            await session.execute(
                text(f"UPDATE {table} SET owner_scope=NULL WHERE id=CAST(:id AS uuid)"), {"id": resource_id}
            )
            if ownership in {"conflicting", "malformed"}:
                value = '"other-owner"' if ownership == "conflicting" else "null"
                await session.execute(
                    text(
                        "UPDATE scoped_resource_bindings SET binding_document=jsonb_set(binding_document, "
                        "'{scoped_creation_scope_id}', CAST(:value AS jsonb)) WHERE resource_id=:id AND scope_id=:root"
                    ),
                    {"value": value, "id": resource_id, "root": path[0].scope_id},
                )
    try:
        before = await get(id=resource_id)
        statements = []

        def query(_conn, _cursor, statement, _parameters, _context, _executemany):
            statements.append(statement.strip())

        event.listen(db.engine.sync_engine, "before_cursor_execute", query)
        try:
            with pytest.raises(CatalogOwnershipUnavailable, match=r"^Catalog ownership is unavailable\.$") as denied:
                if kind == "skill":
                    await ContentCatalogStore(db).upsert_db_skill(
                        id=resource_id,
                        name=before["name"],
                        description="Forbidden unresolved-owner upsert",
                        body=before["body"],
                        files={f"notes-{index}.md": "Forbidden replacement" for index in range(25)},
                    )
                else:
                    await ContentCatalogStore(db).upsert_db_artifact(
                        id=resource_id,
                        name=before["name"],
                        description="Forbidden unresolved-owner upsert",
                        body=before["body"],
                        label=before["label"],
                        icon=before["icon"],
                    )
        finally:
            event.remove(db.engine.sync_engine, "before_cursor_execute", query)
        assert denied.value.code == "CATALOG_OWNERSHIP_UNAVAILABLE"
        assert denied.value.status == 503
        assert len(statements) == 3
        assert all(statement.startswith("SELECT") for statement in statements), statements
        assert await get(id=resource_id) == before
        if kind == "skill":
            async with db.async_session_factory() as session:
                assert (
                    await session.execute(
                        text("SELECT path,content FROM skill_files WHERE skill_id=CAST(:id AS uuid)"),
                        {"id": resource_id},
                    )
                ).all() == [("notes.md", "Fictional support notes")]
    finally:
        if ownership in {"conflicting", "malformed"}:
            async with db.async_session_factory() as session, session.begin():
                await session.execute(
                    text(
                        "UPDATE scoped_resource_bindings SET binding_document=jsonb_set(binding_document, "
                        "'{scoped_creation_scope_id}', to_jsonb(CAST(:owner AS text))) WHERE resource_id=:id"
                    ),
                    {"owner": path[-1].scope_id, "id": resource_id},
                )
