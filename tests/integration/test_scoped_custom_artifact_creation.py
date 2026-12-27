"""Settings draft finalization preserves verified creation scope atomically."""

from uuid import UUID, uuid4

import pytest
from sqlalchemy import delete, event, func, select, text

from agentflow_core.app.artifacts.custom_artifact_service import (
    CustomArtifactDraftInvalidError,
    finalize_custom_artifact_draft,
)
from agentflow_core.artifacts.artifact_service import ArtifactService
from agentflow_core.artifacts.defaults import load_artifact_defaults
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.database.base import ArtifactContentConflict
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import (
    ArtifactInstance,
    ArtifactModel,
    Conversation,
    ConversationGrant,
    ScopedResourceBindingModel,
)
from agentflow_core.identity.scope_partition import canonical_scope_partition
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.scoping.scoped_config_effective_service import compute_effective_resource_decisions
from agentflow_core.scoping.scoped_resource_binding_service import ScopedResourceBindingService
from tests.fixtures.catalog_ownership import active_catalog_owner_writes  # noqa: F401

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.usefixtures("active_catalog_owner_writes")]


@pytest.fixture
async def scoped_draft(processing_tenant):
    db = await get_database()

    async def create(scope_type="hq"):
        root = ScopeRef(provider="external", scope_type="product", scope_id=uuid4().hex)
        leaf = ScopeRef(provider="external", scope_type=scope_type, scope_id=uuid4().hex)
        path = (root,) if scope_type == "product" else (root, leaf)
        conversation_id, draft_id = uuid4().hex, str(uuid4())
        label = f"Scoped brief {draft_id}"
        async with db.async_session_factory() as session:
            session.add(
                Conversation(
                    id=conversation_id,
                    origin_type="user_chat",
                    owner_user_id="scoped-author",
                    scope_partition_key=canonical_scope_partition(
                        processing_tenant,
                        [{"provider": r.provider, "scopeType": r.scope_type, "scopeId": r.scope_id} for r in path],
                    ),
                    origin_metadata={
                        "surface": "artifacts_settings",
                        "custom_artifact_authoring": {"label": label, "description": "Fictional scoped brief"},
                    },
                )
            )
            await session.flush()
            session.add(
                ArtifactInstance(
                    id=draft_id,
                    conversation_id=conversation_id,
                    artifact_type="draft_artifact_renderer",
                    content={
                        "mdx": {
                            "catalog_id": "basic",
                            "source": (
                                '@surface scoped-brief catalog=basic\n\n@root\n<Text id="health">{{/health}}</Text>'
                            ),
                        },
                        "example_data": {"health": "healthy"},
                    },
                    state={},
                )
            )
            await session.commit()
        return draft_id, conversation_id, label, path

    return db, create


async def test_custom_draft_review_is_final_in_both_directions(scoped_draft):
    db, create = scoped_draft
    draft_id, conversation_id, _, _ = await create()
    saved_id, saved_conversation_id, _, _ = await create()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE conversations SET scope_partition_key=NULL WHERE id IN (:first, :second)"),
            {"first": conversation_id, "second": saved_conversation_id},
        )
        spec = next(item for item in load_artifact_defaults() if item.name == "draft_artifact_renderer")
        session.add(
            ArtifactModel(
                id=spec.id,
                name=spec.name,
                label=spec.label,
                description=spec.description,
                body=spec.body,
                icon=spec.icon,
            )
        )
        for cid in (conversation_id, saved_conversation_id):
            session.add(
                ConversationGrant(
                    id=str(uuid4()),
                    conversation_id=cid,
                    grantee_type="user",
                    grantee_id="scoped-author",
                    access_level="owner",
                    grant_source="owner",
                )
            )
    update = ArtifactService.update_artifact_state_for_user_with_action_events
    draft, _, _ = await update(draft_id, {"discarded": True}, "scoped-author")
    assert draft.state["discarded"] is True
    with pytest.raises(ArtifactContentConflict):
        await update(draft_id, {"discarded": False}, "scoped-author")
    with pytest.raises(CustomArtifactDraftInvalidError, match="discarded"):
        await finalize_custom_artifact_draft(draft_id, user_id="scoped-author")

    await finalize_custom_artifact_draft(saved_id, user_id="scoped-author")
    with pytest.raises(ArtifactContentConflict):
        await update(saved_id, {"discarded": True}, "scoped-author")


@pytest.mark.parametrize("scope_type", ["hq", "account"])
async def test_saved_draft_is_available_only_below_creation_scope_and_retry_does_not_rebind(scoped_draft, scope_type):
    db, create = scoped_draft
    draft_id, conversation_id, _label, path = await create(scope_type)
    catalog_id = await finalize_custom_artifact_draft(draft_id, user_id="scoped-author", creation_scope_path=path)
    assert (
        await finalize_custom_artifact_draft(draft_id, user_id="scoped-author", creation_scope_path=path) == catalog_id
    )

    async def database():
        return db

    bindings = await ScopedResourceBindingService(database_provider=database).list_bindings(
        resource_type="artifact_type", resource_id=str(catalog_id)
    )
    by_scope = {(b.scope_type, b.scope_id): b for b in bindings}
    root, leaf = path
    assert len(bindings) == 2
    parent = by_scope[(root.scope_type, root.scope_id)]
    local = by_scope[(leaf.scope_type, leaf.scope_id)]
    assert local.binding_document == {
        "scoped_creation": True,
        "scoped_creation_scope_type": scope_type,
        "scoped_creation_scope_id": leaf.scope_id,
        "enabled": True,
    }
    assert compute_effective_resource_decisions([parent], leaf_scope=root)[0].enabled is False
    assert compute_effective_resource_decisions([parent, local], leaf_scope=leaf)[0].enabled is True
    sibling = ScopeRef(provider=leaf.provider, scope_type=leaf.scope_type, scope_id=uuid4().hex)
    assert compute_effective_resource_decisions([parent], leaf_scope=sibling)[0].enabled is False
    async with db.async_session_factory() as session:
        draft = await session.get(ArtifactInstance, draft_id)
        assert draft.state["saved_artifact_id"] == str(catalog_id)
        conversation = await session.get(Conversation, conversation_id)
        assert conversation.replay_version == 1
        catalog = await session.get(ArtifactModel, catalog_id)
        assert catalog.created_by_user_id == "scoped-author"


async def test_failed_scope_binding_rolls_back_catalog_draft_and_parent_exclusion(scoped_draft):
    db, create = scoped_draft
    draft_id, conversation_id, label, path = await create()
    writes = 0

    def reject_leaf(_conn, _cursor, statement, _parameters, _context, _executemany):
        nonlocal writes
        if statement.startswith("INSERT INTO scoped_resource_bindings"):
            writes += 1
            if writes == 2:
                raise RuntimeError("Injected artifact scope failure")

    event.listen(db.engine.sync_engine, "before_cursor_execute", reject_leaf)
    try:
        with pytest.raises(RuntimeError, match="Injected artifact scope failure"):
            await finalize_custom_artifact_draft(draft_id, user_id="scoped-author", creation_scope_path=path)
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", reject_leaf)
    assert writes == 2
    async with db.async_session_factory() as session:
        assert await session.scalar(select(ArtifactModel).where(ArtifactModel.label == label)) is None
        draft = await session.get(ArtifactInstance, draft_id)
        assert draft.state == {}
        conversation = await session.get(Conversation, conversation_id)
        assert conversation.replay_version == 0
        assert (
            await session.scalar(
                select(ScopedResourceBindingModel).where(ScopedResourceBindingModel.scope_id == path[0].scope_id)
            )
            is None
        )


@pytest.mark.parametrize("wrong_scope", [False, True], ids=["missing-selection", "sibling-selection"])
@pytest.mark.parametrize("scope_type", ["product", "hq"])
async def test_scoped_draft_cannot_be_saved_as_global_or_in_another_scope(scoped_draft, wrong_scope, scope_type):
    db, create = scoped_draft
    draft_id, _conversation_id, label, path = await create(scope_type)
    selected = (path[0], ScopeRef(provider="external", scope_type="hq", scope_id=uuid4().hex)) if wrong_scope else ()
    expected = (
        "Artifact draft must be saved in its authoring scope."
        if wrong_scope
        else "Select the artifact draft's authoring scope before saving."
    )
    with pytest.raises(CustomArtifactDraftInvalidError, match=expected):
        await finalize_custom_artifact_draft(draft_id, user_id="scoped-author", creation_scope_path=selected)
    async with db.async_session_factory() as session:
        assert await session.scalar(select(ArtifactModel).where(ArtifactModel.label == label)) is None
        draft = await session.get(ArtifactInstance, draft_id)
        assert draft.state == {}


async def _create_scoped_catalog_resource(scoped_draft, kind):
    db, create = scoped_draft
    if kind == "artifact":
        draft_id, _conversation_id, _label, path = await create()
        resource_id = str(
            await finalize_custom_artifact_draft(draft_id, user_id="scoped-author", creation_scope_path=path)
        )
    else:
        path = (
            ScopeRef(provider="external", scope_type="product", scope_id=uuid4().hex),
            ScopeRef(provider="external", scope_type="hq", scope_id=uuid4().hex),
        )
        row = await ContentCatalogStore(db).create_db_skill(
            name=f"g5-isolation-{uuid4().hex}",
            description="Fictional scope probe",
            body="Use supplied facts.",
            files={"notes.md": "Fictional support notes"},
            created_by_user_id="scoped-author",
            creation_scope_path=path,
        )
        resource_id = row["id"]
    return db, resource_id, path


@pytest.mark.parametrize("kind", ["artifact", "skill"])
@pytest.mark.parametrize("view", ["owner", "parent", "sibling", "descendant", "legacy", "other-provider"])
async def test_scope_owned_catalog_does_not_expose_definitions_outside_creation_path(
    scoped_draft, processing_tenant, kind, view
):
    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from agentflow_core.app.api_errors import ApiError, api_error_handler
    from agentflow_core.app.endpoints import artifact_types, skills
    from agentflow_core.app.middleware.auth import get_current_user
    from tests.fixtures.principals import authenticated_principal_fixture

    db, resource_id, path = await _create_scoped_catalog_resource(scoped_draft, kind)
    if kind == "artifact":
        router, route = artifact_types.router, "artifact-types"
        legacy = await ContentCatalogStore(db).create_db_artifact(
            name=f"g5_legacy_{uuid4().hex}",
            description="Legacy tenant definition",
            body="Fictional instructions.",
            label="Fictional legacy brief",
            created_by_user_id=None,
            available=True,
        )
    else:
        router, route = skills.router, "skills"
        legacy = await ContentCatalogStore(db).create_db_skill(
            name=f"g5-legacy-{uuid4().hex}",
            description="Legacy tenant definition",
            body="Fictional instructions.",
            created_by_user_id=None,
        )
    selected_path = path if view == "owner" else path[:1]
    if view == "sibling":
        selected_path = (path[0], ScopeRef(provider="external", scope_type="hq", scope_id=uuid4().hex))
    elif view == "descendant":
        selected_path = (*path, ScopeRef(provider="external", scope_type="account", scope_id=uuid4().hex))
    elif view == "legacy":
        selected_path = ()
    elif view == "other-provider":
        selected_path = tuple(
            ScopeRef(provider="other", scope_type=ref.scope_type, scope_id=ref.scope_id) for ref in path
        )
    principal = authenticated_principal_fixture(
        user_id="scoped-author",
        tenant_name=processing_tenant,
        token_scopes=("agentflow:admin",),
        runtime_provider=selected_path[0].provider if selected_path else None,
        runtime_scope_path=tuple(
            {"provider": ref.provider, "scopeType": ref.scope_type, "scopeId": ref.scope_id} for ref in selected_path
        ),
    )

    async def current_user():
        return principal

    app = FastAPI()
    app.add_exception_handler(ApiError, api_error_handler)
    app.include_router(router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = current_user
    get_stored = ContentCatalogStore(db).get_db_artifact if kind == "artifact" else ContentCatalogStore(db).get_db_skill
    before = await get_stored(id=resource_id)
    permitted = view in {"owner", "descendant"}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        listing = await client.get(f"/api/v1/{route}")
        detail = await client.get(f"/api/v1/{route}/{resource_id}")
        assert listing.status_code == 200, listing.text
        observed = {
            "list_contains": resource_id in {row["id"] for row in listing.json()},
            "detail_status": detail.status_code,
        }
        assert observed == {"list_contains": permitted, "detail_status": 200 if permitted else 404}
        if kind == "skill":
            content = await client.get(f"/api/v1/{route}/{resource_id}/files/notes.md")
            assert content.status_code == (200 if view in {"owner", "descendant"} else 404)
            if content.status_code == 200:
                assert content.json()["content"] == "Fictional support notes"
        update = await client.patch(
            f"/api/v1/{route}/{resource_id}",
            json={"description": "Updated fictional description"},
        )
        if view == "owner":
            assert update.status_code == 200, update.text
            assert update.json()["id"] == resource_id
            reopened = await client.get(f"/api/v1/{route}/{resource_id}")
            assert reopened.json()["description"] == "Updated fictional description"
            assert reopened.json()["owner_scope"] == path[-1].model_dump()
        elif view == "descendant":
            assert update.status_code == 403
            label = "Artifact type" if kind == "artifact" else "Skill"
            message = f"{label} definition can only be edited at its creation scope."
            assert update.json() == {
                "request_id": update.headers["X-Request-ID"],
                "code": "artifact_type_scope_mismatch" if kind == "artifact" else "skill_scope_mismatch",
                "message": message,
                "details": None,
                "detail": message,
            }
        else:
            assert update.status_code == 404
    assert legacy["id"] in {row["id"] for row in listing.json()}
    if view != "owner":
        assert (await get_stored(id=resource_id))["description"] == before["description"]
    if permitted:
        assert detail.json()["owner_scope"] == path[-1].model_dump()
        assert detail.json()["editable"] is (view == "owner")


@pytest.mark.parametrize("kind", ["artifact", "skill"])
async def test_availability_reset_or_sibling_grant_cannot_transfer_creation_ownership(
    scoped_draft, processing_tenant, kind
):
    from agentflow_core.context.tool_context import set_auth_principal
    from agentflow_core.extensions.api.artifacts import get_artifact, list_artifacts
    from agentflow_core.scoping.resource_binding_writes import upsert_scoped_resource_binding_in_session
    from agentflow_core.skills import get_skill_by_id
    from tests.fixtures.principals import authenticated_principal_fixture

    db, resource_id, path = await _create_scoped_catalog_resource(scoped_draft, kind)
    sibling = ScopeRef(provider="external", scope_type="hq", scope_id=uuid4().hex)
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            delete(ScopedResourceBindingModel).where(ScopedResourceBindingModel.resource_id == resource_id)
        )
        await upsert_scoped_resource_binding_in_session(
            session,
            provider=sibling.provider,
            scope_type=sibling.scope_type,
            scope_id=sibling.scope_id,
            resource_type="artifact_type" if kind == "artifact" else "skill",
            resource_id=resource_id,
            binding_action="add",
            binding_document={"enabled": True},
        )
    labels = {}
    private_name = None
    private_label = None
    if kind == "artifact":
        for index in range(3):
            name = f"label_fallback_{uuid4().hex}"
            await ContentCatalogStore(db).create_db_artifact(
                name=name,
                label=f"Global label {index}",
                description="Fictional label probe",
                body="Large renderer bodies must not be read for labels.",
                available=True,
                created_by_user_id=None,
            )
            labels[name] = f"Global label {index}"
        async with db.async_session_factory() as session, session.begin():
            private = await session.get(ArtifactModel, resource_id)
            private_name = private.name
            private_label = private.label
            private.archived_at = func.now()
            private.available = False
            global_row = await session.scalar(select(ArtifactModel).where(ArtifactModel.name == next(iter(labels))))
            global_row.archived_at = func.now()
            global_row.available = False
    get = (
        get_artifact
        if kind == "artifact"
        else (lambda db, resource_id: get_skill_by_id(db, UUID(resource_id), include_unavailable=False))
    )
    for selected, expected_owner in [((*path[:1], sibling), None), (path, path[-1])]:
        set_auth_principal(
            authenticated_principal_fixture(
                user_id="catalog-reader",
                tenant_name=processing_tenant,
                runtime_provider="external",
                runtime_scope_path=tuple(
                    {"provider": ref.provider, "scopeType": ref.scope_type, "scopeId": ref.scope_id} for ref in selected
                ),
            )
        )
        definition = (
            await get(resource_id, include_unavailable=True, include_archived=True)
            if kind == "artifact"
            else await get(db, resource_id)
        )
        if kind == "artifact":
            catalog = await list_artifacts(include_unavailable=True, include_archived=True)
            assert (resource_id in {row.id for row in catalog}) is (expected_owner is not None)
            from agentflow_core.artifacts.catalog import get_artifact_labels

            statements = []

            def count_catalog_reads(_conn, _cursor, statement, _parameters, _context, _many, *, counted=statements):
                if "from artifacts" in statement.lower():
                    counted.append(statement)

            event.listen(db.engine.sync_engine, "before_cursor_execute", count_catalog_reads)
            try:
                for names in ([next(iter(labels))], [*labels, private_name]):
                    statements.clear()
                    observed = await get_artifact_labels(db, names)
                    expected = {name: label for name, label in labels.items() if name in names}
                    if expected_owner is not None and private_name in names:
                        expected[private_name] = private_label
                    assert observed == expected
                    assert (
                        len(statements) == 2
                    )  # One narrow label query and one owner-policy batch, independent of names.
                    assert all(
                        "mdx_source" not in statement and "example_data" not in statement for statement in statements
                    )
            finally:
                event.remove(db.engine.sync_engine, "before_cursor_execute", count_catalog_reads)
        if expected_owner is None:
            assert definition is None
        else:
            assert definition is not None
            assert definition.owner_scope == expected_owner


async def test_unpartitioned_draft_saves_as_legacy_global_definition(scoped_draft):
    """Generic MainAgent review/save remains available without a selected scope."""
    db, create = scoped_draft
    draft_id, conversation_id, _label, _path = await create()
    async with db.async_session_factory() as session, session.begin():
        await session.execute(
            text("UPDATE conversations SET scope_partition_key=NULL WHERE id=:id"), {"id": conversation_id}
        )
    catalog_id = await finalize_custom_artifact_draft(draft_id, user_id="scoped-author")
    assert await finalize_custom_artifact_draft(draft_id, user_id="scoped-author") == catalog_id
    async with db.async_session_factory() as session:
        catalog = await session.get(ArtifactModel, catalog_id)
        draft = await session.get(ArtifactInstance, draft_id)
        assert catalog.owner_scope is None
        assert draft.state["saved_artifact_id"] == str(catalog_id)
        assert (
            await session.execute(
                text("SELECT owner_scope IS NULL FROM artifacts WHERE id=CAST(:id AS uuid)"), {"id": str(catalog_id)}
            )
        ).scalar_one() is True


@pytest.mark.parametrize("kind", ["artifact", "skill"])
async def test_definition_created_at_the_directory_root_is_tenant_wide(scoped_draft, kind):
    """A selection of only the directory root is the tenant catalog: no owner and no scope bindings."""
    db, create = scoped_draft
    if kind == "artifact":
        draft_id, _conversation_id, _label, path = await create("product")
        resource_id = str(
            await finalize_custom_artifact_draft(draft_id, user_id="scoped-author", creation_scope_path=path)
        )
        table, resource_type = "artifacts", "artifact_type"
    else:
        row = await ContentCatalogStore(db).create_db_skill(
            name=f"root-selection-{uuid4().hex}",
            description="Fictional root-scope probe",
            body="Use supplied facts.",
            created_by_user_id="scoped-author",
            creation_scope_path=(ScopeRef(provider="external", scope_type="product", scope_id=uuid4().hex),),
        )
        resource_id = row["id"]
        table, resource_type = "skills", "skill"
    async with db.async_session_factory() as session:
        owner_scope = await session.scalar(
            text(f"SELECT owner_scope FROM {table} WHERE id = CAST(:id AS uuid)"), {"id": resource_id}
        )
        bindings = await session.scalars(
            select(ScopedResourceBindingModel).where(
                ScopedResourceBindingModel.resource_type == resource_type,
                ScopedResourceBindingModel.resource_id == resource_id,
            )
        )
        assert (owner_scope, bindings.all()) == (None, [])
