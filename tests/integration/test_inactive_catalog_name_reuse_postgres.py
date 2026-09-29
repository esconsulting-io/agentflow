"""PostgreSQL coverage for reusing names from inactive catalog rows."""

from __future__ import annotations

import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from framework.artifacts import get_artifact
from framework.database.connection import get_database

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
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
            await database.restore_db_artifact(archived_artifact["id"])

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
