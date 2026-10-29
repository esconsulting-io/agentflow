"""Settings draft finalization preserves verified creation scope atomically."""

from uuid import uuid4

import pytest
from sqlalchemy import event, select

from framework.database.connection import get_database
from framework.database.migration_models import (
    ArtifactInstance,
    ArtifactModel,
    Conversation,
    ScopedResourceBindingModel,
)
from framework.plugins.contracts import ScopeRef
from framework.services.custom_artifact_service import CustomArtifactDraftInvalidError, finalize_custom_artifact_draft
from framework.services.runtime_scope_policy_snapshot_service import canonical_scope_partition
from framework.services.scoped_config_effective_service import compute_effective_resource_decisions
from framework.services.scoped_resource_binding_service import ScopedResourceBindingService

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.fixture
async def scoped_draft(processing_tenant):
    db = await get_database()

    async def create(scope_type="hq"):
        root = ScopeRef(provider="external", scope_type="product", scope_id=uuid4().hex)
        leaf = ScopeRef(provider="external", scope_type=scope_type, scope_id=uuid4().hex)
        path = (root, leaf)
        conversation_id, draft_id = uuid4().hex, str(uuid4())
        label = f"Scoped brief {draft_id}"
        async with db.async_session_factory() as session:
            session.add(
                Conversation(
                    id=conversation_id,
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
async def test_scoped_draft_cannot_be_saved_as_global_or_in_another_scope(scoped_draft, wrong_scope):
    db, create = scoped_draft
    draft_id, _conversation_id, label, path = await create()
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
