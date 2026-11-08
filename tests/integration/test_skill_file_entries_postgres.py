"""PostgreSQL coverage for batched skill support-file metadata."""

from __future__ import annotations

import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text

from framework.database.connection import parse_database_url
from framework.database.postgresql import PostgreSQLDatabase
from framework.skills import SkillFileEntry, list_skill_file_entries

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


async def _make_database() -> PostgreSQLDatabase:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    return database


async def test_bulk_file_entries_stays_one_query_as_skill_count_grows() -> None:
    database = await _make_database()
    skill_ids = [uuid4() for _ in range(5)]
    suffix = uuid4().hex
    query_count = 0
    listener_installed = False

    def count_file_entry_queries(conn, cursor, statement, parameters, context, executemany) -> None:  # noqa: ARG001
        nonlocal query_count
        if "FROM skill_files" in statement and "octet_length(content)" in statement:
            query_count += 1

    try:
        async with database.async_session_factory() as session:
            for index, skill_id in enumerate(skill_ids):
                await session.execute(
                    text("INSERT INTO skills (id, name, description, body) VALUES (:id, :name, :description, :body)"),
                    {
                        "id": skill_id,
                        "name": f"batch-file-listing-{suffix}-{index}",
                        "description": "Batch file listing integration fixture",
                        "body": "# Skill body",
                    },
                )
                await session.execute(
                    text("INSERT INTO skill_files (skill_id, path, content) VALUES (:id, :path, :content)"),
                    {"id": skill_id, "path": "references/guide.md", "content": f"guide-{index}"},
                )
            await session.execute(
                text(
                    "INSERT INTO skill_files (skill_id, path, content) "
                    "VALUES (:id, 'SKILL.md', 'must stay excluded'), "
                    "(:id, 'assets/a.txt', 'é')"
                ),
                {"id": skill_ids[0]},
            )
            await session.commit()

        assert database.engine is not None
        event.listen(database.engine.sync_engine, "before_cursor_execute", count_file_entry_queries)
        listener_installed = True

        one_skill = await list_skill_file_entries(database, [str(skill_ids[0])])
        one_skill_query_count = query_count
        query_count = 0
        five_skills = await list_skill_file_entries(database, [str(skill_id) for skill_id in skill_ids])
        five_skill_query_count = query_count

        assert one_skill_query_count == five_skill_query_count == 1
        assert one_skill[str(skill_ids[0])] == [
            SkillFileEntry(path="assets/a.txt", size=2),
            SkillFileEntry(path="references/guide.md", size=7),
        ]
        assert list(five_skills) == [str(skill_id) for skill_id in skill_ids]
        assert all("SKILL.md" not in {entry.path for entry in entries} for entries in five_skills.values())
    finally:
        if listener_installed and database.engine is not None:
            event.remove(database.engine.sync_engine, "before_cursor_execute", count_file_entry_queries)
        async with database.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM skills WHERE id = ANY(:skill_ids)"),
                {"skill_ids": [UUID(str(skill_id)) for skill_id in skill_ids]},
            )
            await session.commit()
        await database.close()
