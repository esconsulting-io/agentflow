"""Skill rows, files, and scoped availability commit or roll back together."""

from uuid import uuid4

import pytest
from sqlalchemy import event, text

from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.database.connection import get_database
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.scoping.scoped_config_effective_service import compute_effective_resource_decisions
from agentflow_core.scoping.scoped_resource_binding_service import ScopedResourceBindingService
from tests.fixtures import catalog_ownership

active_catalog_owner_writes = catalog_ownership.active_catalog_owner_writes

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


@pytest.fixture
async def database(processing_tenant, active_catalog_owner_writes):
    return await get_database()


@pytest.mark.parametrize("scope_type", ["hq", "account"])
async def test_created_skill_inherits_only_below_its_creation_scope(database, scope_type):
    root = ScopeRef(provider="external", scope_type="product", scope_id=str(uuid4()))
    leaf = ScopeRef(provider="external", scope_type=scope_type, scope_id=str(uuid4()))
    name = f"studio-summary-{uuid4().hex}"
    row = await ContentCatalogStore(database).create_db_skill(
        name=name,
        description="Summarize supplied studio notes",
        body="Use supplied facts.",
        files={"references/notes.md": "Fictional studio notes"},
        created_by_user_id=None,
        creation_scope_path=(root, leaf),
    )

    async def get_database():
        return database

    service = ScopedResourceBindingService(database_provider=get_database)
    try:
        bindings = await service.list_bindings(resource_type="skill", resource_id=row["id"])
        by_scope = {(binding.scope_type, binding.scope_id): binding for binding in bindings}
        assert len(bindings) == 2
        root_binding = by_scope[(root.scope_type, root.scope_id)]
        leaf_binding = by_scope[(leaf.scope_type, leaf.scope_id)]
        # Parent and sibling paths only see the root exclusion. The owner and
        # its descendants see the later inclusion in their resolved ancestry.
        parent = compute_effective_resource_decisions([root_binding], leaf_scope=root)
        local = compute_effective_resource_decisions([root_binding, leaf_binding], leaf_scope=leaf)
        assert parent[0].enabled is False
        assert local[0].enabled is True
        assert leaf_binding.binding_document["scoped_creation_scope_id"] == leaf.scope_id
        async with database.async_session_factory() as session:
            files = await session.execute(
                text("SELECT path, content FROM skill_files WHERE skill_id = CAST(:id AS uuid)"), {"id": row["id"]}
            )
            assert files.all() == [("references/notes.md", "Fictional studio notes")]
    finally:
        async with database.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM scoped_resource_bindings WHERE resource_type = 'skill' AND resource_id = :id"),
                {"id": row["id"]},
            )
            await session.execute(text("DELETE FROM skills WHERE id = CAST(:id AS uuid)"), {"id": row["id"]})
            await session.commit()


async def test_scope_binding_failure_rolls_back_skill_files_and_parent_exclusion(database):
    root = ScopeRef(provider="external", scope_type="product", scope_id=str(uuid4()))
    leaf = ScopeRef(provider="external", scope_type="account", scope_id=str(uuid4()))
    name = f"studio-summary-{uuid4().hex}"
    binding_writes = 0

    def reject_leaf(conn, cursor, statement, parameters, context, executemany):
        nonlocal binding_writes
        if statement.startswith("INSERT INTO scoped_resource_bindings"):
            binding_writes += 1
            if binding_writes == 2:
                raise RuntimeError("Injected leaf binding failure")

    event.listen(database.engine.sync_engine, "before_cursor_execute", reject_leaf)
    try:
        with pytest.raises(RuntimeError, match="Injected leaf binding failure"):
            await ContentCatalogStore(database).create_db_skill(
                name=name,
                description="Rollback fixture",
                body="Use supplied facts.",
                files={"references/notes.md": "Fictional notes"},
                created_by_user_id=None,
                creation_scope_path=(root, leaf),
            )
    finally:
        event.remove(database.engine.sync_engine, "before_cursor_execute", reject_leaf)
    assert binding_writes == 2
    assert await ContentCatalogStore(database).get_db_skill(name=name, include_unavailable=True) is None
    async with database.async_session_factory() as session:
        bindings = await session.execute(
            text("SELECT count(*) FROM scoped_resource_bindings WHERE provider = :provider AND scope_id = :id"),
            {"provider": root.provider, "id": root.scope_id},
        )
        assert bindings.scalar_one() == 0


@pytest.mark.parametrize("file_count", [1, 8])
async def test_scoped_creation_batches_support_files(database, file_count):
    root = ScopeRef(provider="external", scope_type="product", scope_id=str(uuid4()))
    leaf = ScopeRef(provider="external", scope_type="account", scope_id=str(uuid4()))
    writes = 0

    def count_file_writes(conn, cursor, statement, parameters, context, executemany):
        nonlocal writes
        if statement.startswith("INSERT INTO skill_files"):
            writes += 1

    event.listen(database.engine.sync_engine, "before_cursor_execute", count_file_writes)
    try:
        row = await ContentCatalogStore(database).create_db_skill(
            name=f"studio-summary-{uuid4().hex}",
            description="Batch fixture",
            body="Use supplied facts.",
            files={f"references/note-{index}.md": f"Fictional note {index}" for index in range(file_count)},
            created_by_user_id=None,
            creation_scope_path=(root, leaf),
        )
    finally:
        event.remove(database.engine.sync_engine, "before_cursor_execute", count_file_writes)
    try:
        assert writes == 1
        async with database.async_session_factory() as session:
            count = await session.execute(
                text("SELECT count(*) FROM skill_files WHERE skill_id = CAST(:id AS uuid)"), {"id": row["id"]}
            )
            assert count.scalar_one() == file_count
    finally:
        async with database.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM scoped_resource_bindings WHERE resource_type = 'skill' AND resource_id = :id"),
                {"id": row["id"]},
            )
            await session.execute(text("DELETE FROM skills WHERE id = CAST(:id AS uuid)"), {"id": row["id"]})
            await session.commit()
