"""Skill lookups preserve name precedence; detail and support-file reads release their single lease."""

import json
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text

from app.api_errors import ApiError
from app.endpoints import skills
from framework.skills import get_skill
from tests.integration.test_settings_catalog_read_leases import catalog_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]


async def test_skill_lookup_is_indexed_name_first_and_preserves_disabled_visibility(monkeypatch):
    async with catalog_fixture(monkeypatch, 2) as (db, ids, body, principal, suffix):
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE skills SET name=:name WHERE id=:id"), {"name": str(ids[0]), "id": ids[1]}
            )
            await session.commit()
        queries = []

        def query(conn, cursor, statement, parameters, context, executemany):
            queries.append(statement)

        event.listen(db.engine.sync_engine, "after_cursor_execute", query)
        try:
            match = await get_skill(db, str(ids[0]))
            assert match.id == str(ids[1])  # Name match wins over the other row's ID.
            assert len(queries) == 2 and "id::text =" not in queries[0]
            assert "AS receipts" in queries[1] and "scoped_resource_bindings" in queries[1]
            assert match.body == body
        finally:
            event.remove(db.engine.sync_engine, "after_cursor_execute", query)
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE skills SET available=false WHERE id=:id"), {"id": ids[1]})
            await session.commit()
        assert (await get_skill(db, str(ids[0]))).id == str(ids[0])
        assert (await get_skill(db, str(ids[0]), include_unavailable=True)).id == str(ids[1])
        assert await get_skill(db, str(ids[0]).upper()) is None  # ID matching remains canonical/case-sensitive.
        assert await get_skill(db, str(uuid4())) is None
        assert await get_skill(db, "not-a-uuid-or-skill") is None
        assert db.engine.sync_engine.pool.checkedout() == 0


@pytest.mark.parametrize("kind", ["detail", "file"])
async def test_skill_detail_and_file_reads_share_one_connection(monkeypatch, kind):
    async with catalog_fixture(monkeypatch, 1) as (db, ids, body, principal, suffix):
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO skill_files (skill_id,path,content) VALUES "
                    "(:id,'z.txt','z'),(:id,'a/deep/file.json','{}')"
                ),
                {"id": ids[0]},
            )
            await session.execute(
                text(
                    "UPDATE skills SET required_tools=CAST(:tools AS jsonb), "
                    "frontmatter=CAST(:frontmatter AS jsonb) WHERE id=:id"
                ),
                {
                    "id": ids[0],
                    "tools": json.dumps(["search_web", "read_url"]),
                    "frontmatter": json.dumps({"owner": "Fixture", "nested": {"enabled": True}}),
                },
            )
            await session.commit()
        statements = []
        leases = []
        transferred_bodies = []
        ownership_columns = []

        def query(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)
            columns = [field[0] for field in cursor.description]
            if "FROM skills " in statement and "AS receipts" in statement:
                ownership_columns.append(set(columns))
            elif "FROM skills " in statement:
                transferred_bodies.extend(row[columns.index("body")] for row in cursor._rows)

        def checkout(*args):
            leases.append(1)

        event.listen(db.engine.sync_engine, "after_cursor_execute", query)
        event.listen(db.engine.sync_engine, "checkout", checkout)
        try:
            if kind == "detail":
                result = (await skills.get_skill_detail(UUID(ids[0]), current_user=principal)).model_dump()
                assert result["body"] == body
                assert result["frontmatter"] == {"owner": "Fixture", "nested": {"enabled": True}}
                assert [agent["name"] for agent in result["agents"]] == [suffix]
                assert result["files"] == [
                    {"path": "a/deep/file.json", "size": 2},
                    {"path": "references/guide.md", "size": 2},
                    {"path": "z.txt", "size": 1},
                ]
                assert result["required_tools"] == ["read_url", "search_web"]
            else:
                result = (
                    await skills.get_skill_file(UUID(ids[0]), "references/guide.md", current_user=principal)
                ).model_dump()
                assert result == {"path": "references/guide.md", "content": "é"}
                assert transferred_bodies == [None]
            assert len(statements) == (4 if kind == "detail" else 3)
            assert ownership_columns == [{"id", "owner_scope", "receipts"}]
            assert len(leases) == 1
            assert db.engine.sync_engine.pool.checkedout() == 0
        finally:
            event.remove(db.engine.sync_engine, "after_cursor_execute", query)
            event.remove(db.engine.sync_engine, "checkout", checkout)
        with pytest.raises(ApiError) as exc:
            await skills.get_skill_file(UUID(ids[0]), "missing.txt", current_user=principal)
        assert exc.value.status_code == 404
        assert exc.value.body.model_dump() == {
            "code": "skill_file_not_found",
            "message": f"File 'missing.txt' not found for skill 'catalog_{suffix}_000'",
            "details": {"skill_id": ids[0], "file_path": "missing.txt"},
        }
        assert db.engine.sync_engine.pool.checkedout() == 0


async def test_single_file_skill_has_empty_detail_files_and_missing_skills_are_404(monkeypatch):
    async with catalog_fixture(monkeypatch, 1) as (db, ids, body, principal, suffix):
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM skill_files WHERE skill_id=:id"), {"id": ids[0]})
            await session.execute(text("DELETE FROM agent_skills WHERE skill_id=:id"), {"id": ids[0]})
            await session.commit()
        result = (await skills.get_skill_detail(UUID(ids[0]), current_user=principal)).model_dump()
        assert result["files"] == [] and result["agents"] == []
        assert result["body"] == body
        missing = uuid4()
        with pytest.raises(ApiError) as exc:
            await skills.get_skill_detail(missing, current_user=principal)
        assert (exc.value.status_code, exc.value.body.code) == (404, "skill_not_found")
        assert db.engine.sync_engine.pool.checkedout() == 0
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE skills SET owner_scope=CAST(:owner AS jsonb) WHERE id=CAST(:id AS uuid)"),
                {"owner": json.dumps({"provider": "\t", "scope_type": "hq", "scope_id": "one"}), "id": ids[0]},
            )
        for read in [
            skills.get_skill_detail(UUID(ids[0]), current_user=principal),
            skills.get_skill_file(UUID(ids[0]), "references/guide.md", current_user=principal),
        ]:
            with pytest.raises(ApiError) as invalid:
                await read
            assert invalid.value.status_code == 404
            assert db.engine.sync_engine.pool.checkedout() == 0
