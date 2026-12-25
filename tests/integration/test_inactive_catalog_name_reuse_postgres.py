"""PostgreSQL coverage for reusing names from inactive catalog rows."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from agentflow_core.agent_tool_requirements import read_resource_graph
from agentflow_core.artifacts import get_artifact, list_artifacts
from agentflow_core.artifacts.catalog import get_artifact_labels
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.database.catalog_origins import read_active_definition_id
from agentflow_core.database.connection import get_database
from agentflow_core.skills import get_skill_by_id, list_skills
from tests.utils.catalog_writes import CatalogWrites

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


@pytest.mark.asyncio
async def test_inactive_skill_and_artifact_names_can_be_recreated(processing_tenant: str) -> None:
    database = await get_database()
    suffix = uuid4().hex
    skill_name = f"reuse-skill-{suffix}"
    artifact_name = f"reuse_artifact_{suffix}"
    skill_ids: list[UUID] = []
    artifact_ids: list[UUID] = []

    try:
        deleted_skill = await ContentCatalogStore(database).create_db_skill(
            name=skill_name,
            description="Old inactive skill",
            body="Old skill body",
            created_by_user_id="integration-test",
        )
        skill_ids.append(UUID(deleted_skill["id"]))
        assert await ContentCatalogStore(database).delete_db_skill(deleted_skill["id"])

        recreated_skill = await ContentCatalogStore(database).create_db_skill(
            name=skill_name,
            description="Recreated skill",
            body="New skill body",
            created_by_user_id="integration-test",
        )
        skill_ids.append(UUID(recreated_skill["id"]))
        assert recreated_skill["id"] != deleted_skill["id"]
        assert (await ContentCatalogStore(database).get_db_skill(name=skill_name))["id"] == recreated_skill["id"]

        with pytest.raises(IntegrityError):
            await ContentCatalogStore(database).create_db_skill(
                name=skill_name,
                description="Duplicate active skill",
                body="Duplicate body",
                created_by_user_id="integration-test",
            )

        archived_artifact = await ContentCatalogStore(database).create_db_artifact(
            name=artifact_name,
            description="Old inactive artifact",
            body="Old teaching prompt",
            label="Old artifact",
            created_by_user_id="integration-test",
            available=True,
        )
        artifact_ids.append(UUID(archived_artifact["id"]))
        assert await CatalogWrites(database).archive_db_artifact(archived_artifact["id"], artifact_name)

        recreated_artifact = await ContentCatalogStore(database).create_db_artifact(
            name=artifact_name,
            description="Recreated artifact",
            body="New teaching prompt",
            label="New artifact",
            created_by_user_id="integration-test",
            available=True,
        )
        artifact_ids.append(UUID(recreated_artifact["id"]))
        assert recreated_artifact["id"] != archived_artifact["id"]
        assert (
            await ContentCatalogStore(database).get_db_artifact(
                name=artifact_name,
                include_unavailable=True,
                include_archived=True,
            )
        )["id"] == recreated_artifact["id"]
        assert (
            await get_artifact(database, artifact_name, include_unavailable=True, include_archived=True)
        ).id == recreated_artifact["id"]
        assert (
            await get_artifact(database, archived_artifact["id"], include_unavailable=True, include_archived=True)
        ).id == archived_artifact["id"]

        with pytest.raises(IntegrityError):
            await ContentCatalogStore(database).create_db_artifact(
                name=artifact_name,
                description="Duplicate active artifact",
                body="Duplicate prompt",
                label="Duplicate artifact",
                created_by_user_id="integration-test",
                available=True,
            )
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM artifacts WHERE id = ANY(:ids)"), {"ids": artifact_ids})
            await session.execute(text("DELETE FROM skills WHERE id = ANY(:ids)"), {"ids": skill_ids})
            await session.commit()


@pytest.mark.asyncio
async def test_deleted_skill_is_hidden_from_readers_and_can_be_restored_or_its_name_created_again(
    _legacy_lifecycle_database,
    processing_tenant: str,
) -> None:
    """Fails when a skill archived by delete still reaches a reader, when restoring it or creating its name again
    does not make a live row, or when the legacy ``is_active`` stops following ``archived_at`` (CQ-093)."""
    database = await get_database()
    name = f"archived-skill-{uuid4().hex[:12]}"
    skill_ids: list[UUID] = []

    async def readers(skill_id: str) -> tuple[bool, ...]:
        async with database.async_session_factory() as session:
            definition = await read_active_definition_id(session, "skill", skill_id)
            graph = await read_resource_graph(session)
        return (
            await ContentCatalogStore(database).get_db_skill(id=skill_id, include_unavailable=True) is not None,
            await ContentCatalogStore(database).get_db_skill(name=name, include_unavailable=True) is not None,
            name in {skill.name for skill in await list_skills(db=database, include_unavailable=True)},
            await get_skill_by_id(database, UUID(skill_id), include_unavailable=True) is not None,
            definition is not None,
            ("skill", name) in graph,
        )

    async def stored() -> list[tuple[bool, bool]]:
        async with database.async_session_factory() as session:
            rows = await session.execute(
                text("SELECT archived_at IS NULL, is_active FROM skills WHERE name = :name ORDER BY created_at"),
                {"name": name},
            )
            return [(row[0], row[1]) for row in rows]

    live = (True,) * 6
    hidden = (False,) * 6
    try:
        first = await ContentCatalogStore(database).create_db_skill(
            name=name, description="First", body="First body", created_by_user_id="integration-test"
        )
        skill_ids.append(UUID(first["id"]))
        assert await readers(first["id"]) == live
        assert await ContentCatalogStore(database).update_db_skill(first["id"], description="Renamed") is not None

        assert await ContentCatalogStore(database).delete_db_skill(first["id"])
        assert await readers(first["id"]) == hidden
        assert await ContentCatalogStore(database).update_db_skill(first["id"], description="Ghost") is None
        assert await stored() == [(False, False)]

        restored = await ContentCatalogStore(database).upsert_db_skill(
            id=first["id"], name=name, description="Restored", body="Restored body"
        )
        assert restored["id"] == first["id"]
        assert await readers(first["id"]) == live
        assert await stored() == [(True, True)]

        assert await ContentCatalogStore(database).delete_db_skill(first["id"])
        second = await ContentCatalogStore(database).create_db_skill(
            name=name, description="Second", body="Second body", created_by_user_id="integration-test"
        )
        skill_ids.append(UUID(second["id"]))
        assert second["id"] != first["id"]
        assert await readers(second["id"]) == live
        assert (await ContentCatalogStore(database).get_db_skill(name=name) or {})["description"] == "Second"
        assert await stored() == [(False, False), (True, True)]
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM skills WHERE id = ANY(:ids)"), {"ids": skill_ids})


async def test_archived_artifact_type_is_hidden_and_its_name_restorable(
    _legacy_lifecycle_database, processing_tenant: str
) -> None:
    """Fails when an artifact type archived through archived_at still reads as live, the legacy is_active flag stops
    following archived_at, or the archived id or name cannot be live again (CQ-093 expand)."""
    database = await get_database()
    name = f"archived_at_artifact_{uuid4().hex}"
    ids: list[UUID] = []

    async def legacy_flags() -> dict[str, tuple[bool, bool]]:
        async with database.async_session_factory() as session:
            rows = await session.execute(
                text("SELECT id::text, archived_at IS NULL, is_active FROM artifacts WHERE id = ANY(:ids)"),
                {"ids": ids},
            )
            return {row[0]: (row[1], row[2]) for row in rows}

    async def streaming_names() -> set[str]:
        async with database.async_session_factory() as session:
            rows = await session.execute(text("SELECT name FROM artifacts WHERE archived_at IS NULL"))
            return {row[0] for row in rows}

    try:
        created = await ContentCatalogStore(database).create_db_artifact(
            name=name,
            description="Archived type",
            body="Teaching prompt",
            label="Archived label",
            created_by_user_id="integration-test",
            available=True,
        )
        artifact_id = created["id"]
        ids.append(UUID(artifact_id))
        assert created["is_active"] is True
        assert await legacy_flags() == {artifact_id: (True, True)}

        assert await CatalogWrites(database).archive_db_artifact(artifact_id, name)
        assert await legacy_flags() == {artifact_id: (False, False)}
        assert not await CatalogWrites(database).archive_db_artifact(artifact_id, name)

        # Every live reader hides it.
        assert await ContentCatalogStore(database).get_db_artifact(id=artifact_id, include_unavailable=True) is None
        assert await ContentCatalogStore(database).get_db_artifact(name=name, include_unavailable=True) is None
        assert await get_artifact(database, artifact_id, include_unavailable=True) is None
        assert name not in {a.name for a in await list_artifacts(db=database, include_unavailable=True)}
        assert name not in await streaming_names()
        assert await CatalogWrites(database).update_db_artifact(artifact_id, name, None, description="Edited") is None

        # Readers that list archived types show it as archived (the wire's computed ``archived``).
        archived_row = await ContentCatalogStore(database).get_db_artifact(
            id=artifact_id, include_unavailable=True, include_archived=True
        )
        assert archived_row is not None and archived_row["is_active"] is False
        listed = {
            a.id: a
            for a in await list_artifacts(db=database, include_unavailable=True, include_archived=True, names=[name])
        }
        assert listed[artifact_id].is_active is False
        assert (await get_artifact_labels(database, [name])) == {name: "Archived label"}

        # The pre-expand writer (rolling deploy) flips is_active; archived_at follows.
        async with database.async_session_factory() as session:
            await session.execute(
                text("UPDATE artifacts SET is_active = true WHERE id = CAST(:id AS uuid)"), {"id": artifact_id}
            )
            await session.commit()
        assert await legacy_flags() == {artifact_id: (True, True)}
        assert await CatalogWrites(database).archive_db_artifact(artifact_id, name)

        # Upserting the archived id restores the same row.
        restored = await ContentCatalogStore(database).upsert_db_artifact(
            id=artifact_id,
            name=name,
            description="Restored type",
            body="Teaching prompt",
            label="Archived label",
            icon="sparkles",
            created_by_user_id="integration-test",
        )
        assert restored["id"] == artifact_id and restored["is_active"] is True
        assert await legacy_flags() == {artifact_id: (True, True)}
        assert (await get_artifact(database, name)).id == artifact_id
        assert name in await streaming_names()

        # Archived again, the name can be created as a new live row.
        assert await CatalogWrites(database).archive_db_artifact(artifact_id, name)
        recreated = await ContentCatalogStore(database).create_db_artifact(
            name=name,
            description="Recreated type",
            body="Teaching prompt",
            label="New label",
            created_by_user_id="integration-test",
            available=True,
        )
        ids.append(UUID(recreated["id"]))
        assert recreated["id"] != artifact_id
        assert (await get_artifact(database, name)).id == recreated["id"]
        assert await legacy_flags() == {artifact_id: (False, False), recreated["id"]: (True, True)}
        assert (await get_artifact_labels(database, [name])) == {name: "New label"}
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM artifacts WHERE id = ANY(:ids)"), {"ids": ids})
            await session.commit()
