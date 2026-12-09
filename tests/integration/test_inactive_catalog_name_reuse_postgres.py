"""PostgreSQL coverage for reusing names from inactive catalog rows."""

from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from framework.artifacts import get_artifact
from framework.database.catalog_origins import read_active_definition_id
from framework.database.connection import get_database
from framework.services.agent_tool_requirements import read_resource_graph
from framework.skills import get_skill_by_id, list_skills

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
        deleted_skill = await database.create_db_skill(
            name=skill_name,
            description="Old inactive skill",
            body="Old skill body",
            created_by_user_id="integration-test",
        )
        skill_ids.append(UUID(deleted_skill["id"]))
        assert await database.delete_db_skill(deleted_skill["id"])

        recreated_skill = await database.create_db_skill(
            name=skill_name,
            description="Recreated skill",
            body="New skill body",
            created_by_user_id="integration-test",
        )
        skill_ids.append(UUID(recreated_skill["id"]))
        assert recreated_skill["id"] != deleted_skill["id"]
        assert (await database.get_db_skill(name=skill_name))["id"] == recreated_skill["id"]

        with pytest.raises(IntegrityError):
            await database.create_db_skill(
                name=skill_name,
                description="Duplicate active skill",
                body="Duplicate body",
                created_by_user_id="integration-test",
            )

        archived_artifact = await database.create_db_artifact(
            name=artifact_name,
            description="Old inactive artifact",
            body="Old teaching prompt",
            label="Old artifact",
            created_by_user_id="integration-test",
            available=True,
        )
        artifact_ids.append(UUID(archived_artifact["id"]))
        assert await database.archive_db_artifact(archived_artifact["id"], artifact_name)

        recreated_artifact = await database.create_db_artifact(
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
            await database.get_db_artifact(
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
            await database.create_db_artifact(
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
            await database.get_db_skill(id=skill_id, include_unavailable=True) is not None,
            await database.get_db_skill(name=name, include_unavailable=True) is not None,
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
        first = await database.create_db_skill(
            name=name, description="First", body="First body", created_by_user_id="integration-test"
        )
        skill_ids.append(UUID(first["id"]))
        assert await readers(first["id"]) == live
        assert await database.update_db_skill(first["id"], description="Renamed") is not None

        assert await database.delete_db_skill(first["id"])
        assert await readers(first["id"]) == hidden
        assert await database.update_db_skill(first["id"], description="Ghost") is None
        assert await stored() == [(False, False)]

        restored = await database.upsert_db_skill(
            id=first["id"], name=name, description="Restored", body="Restored body"
        )
        assert restored["id"] == first["id"]
        assert await readers(first["id"]) == live
        assert await stored() == [(True, True)]

        assert await database.delete_db_skill(first["id"])
        second = await database.create_db_skill(
            name=name, description="Second", body="Second body", created_by_user_id="integration-test"
        )
        skill_ids.append(UUID(second["id"]))
        assert second["id"] != first["id"]
        assert await readers(second["id"]) == live
        assert (await database.get_db_skill(name=name) or {})["description"] == "Second"
        assert await stored() == [(False, False), (True, True)]
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM skills WHERE id = ANY(:ids)"), {"ids": skill_ids})
            await session.commit()
