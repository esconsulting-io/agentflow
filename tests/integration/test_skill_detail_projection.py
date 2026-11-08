"""Skill detail/file reads preserve lookup precedence and release their single lease."""

import json
from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy import event, text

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
            await session.execute(text("UPDATE skills SET enabled=false WHERE id=:id"), {"id": ids[1]})
            await session.commit()
        assert (await get_skill(db, str(ids[0]))).id == str(ids[0])
        assert (await get_skill(db, str(ids[0]), include_disabled=True)).id == str(ids[1])
        assert await get_skill(db, str(ids[0]).upper()) is None  # ID matching remains canonical/case-sensitive.
        assert await get_skill(db, str(uuid4())) is None
        assert await get_skill(db, "not-a-uuid-or-skill") is None
        assert db.engine.sync_engine.pool.checkedout() == 0


@pytest.mark.parametrize("kind", ["detail", "file", "root"])
async def test_skill_detail_and_content_reads_share_one_connection(monkeypatch, kind):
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
        file_columns = []
        ownership_columns = []

        def query(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)
            columns = [field[0] for field in cursor.description]
            if "FROM skills " in statement and "AS receipts" in statement:
                ownership_columns.append(set(columns))
            elif "FROM skills " in statement:
                transferred_bodies.extend(row[columns.index("body")] for row in cursor._rows)
            if "FROM skill_files" in statement:
                file_columns.append(set(columns))

        def checkout(*args):
            leases.append(1)

        event.listen(db.engine.sync_engine, "after_cursor_execute", query)
        event.listen(db.engine.sync_engine, "checkout", checkout)
        try:
            if kind == "detail":
                result = (await skills.get_skill_details(str(ids[0]), current_user=principal)).model_dump()
                assert result["body"] == body
                assert result["frontmatter"] == {"owner": "Fixture", "nested": {"enabled": True}}
                assert result["agents"] == [suffix]
                assert result["files"] == [
                    {"path": "a/deep/file.json", "size": 2},
                    {"path": "references/guide.md", "size": 2},
                    {"path": "z.txt", "size": 1},
                ]
                assert result["required_tools"] == ["read_url", "search_web"]
            else:
                path = "references/guide.md" if kind == "file" else None
                result = (
                    await skills.get_skill_content(str(ids[0]), file_path=path, current_user=principal)
                ).model_dump()
                assert result["id"] == str(ids[0]) and result["file_path"] == path
                assert result["content"] == (
                    "é"
                    if path
                    else body + "\n\n---\nAvailable files (use load_skill with file_path to read):"
                    "\n  a/deep/file.json\n  references/guide.md\n  z.txt"
                )
                if not path:
                    assert file_columns == [{"skill_id", "path", "octet_length"}]
                if path:
                    assert transferred_bodies == [None]
            assert len(statements) == (4 if kind == "detail" else 3)
            assert ownership_columns == [{"id", "owner_scope", "receipts"}]
            assert len(leases) == 1
            assert db.engine.sync_engine.pool.checkedout() == 0
        finally:
            event.remove(db.engine.sync_engine, "after_cursor_execute", query)
            event.remove(db.engine.sync_engine, "checkout", checkout)
        with pytest.raises(HTTPException) as exc:
            await skills.get_skill_content(str(ids[0]), file_path="missing.txt", current_user=principal)
        assert exc.value.status_code == 404
        assert exc.value.detail == f"File 'missing.txt' not found for skill 'catalog_{suffix}_000'"
        assert db.engine.sync_engine.pool.checkedout() == 0


async def test_single_file_skill_has_empty_detail_files_and_missing_skills_are_404(monkeypatch):
    async with catalog_fixture(monkeypatch, 1) as (db, ids, body, principal, suffix):
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM skill_files WHERE skill_id=:id"), {"id": ids[0]})
            await session.execute(text("DELETE FROM agent_skills WHERE skill_id=:id"), {"id": ids[0]})
            await session.commit()
        result = (await skills.get_skill_details(ids[0], current_user=principal)).model_dump()
        assert result["files"] == [] and result["agents"] == []
        assert result["body"] == body
        assert (await skills.get_skill_content(ids[0], file_path=None, current_user=principal)).content == body
        with pytest.raises(HTTPException) as exc:
            await skills.get_skill_details("missing-skill", current_user=principal)
        assert exc.value.status_code == 404 and exc.value.detail == "Skill 'missing-skill' not found"
        assert db.engine.sync_engine.pool.checkedout() == 0
        async with db.async_session_factory() as session, session.begin():
            await session.execute(
                text("UPDATE skills SET owner_scope=CAST(:owner AS jsonb) WHERE id=CAST(:id AS uuid)"),
                {"owner": json.dumps({"provider": "\t", "scope_type": "hq", "scope_id": "one"}), "id": ids[0]},
            )
        for read in [skills.get_skill_details, skills.get_skill_content]:
            with pytest.raises(HTTPException) as invalid:
                await read(ids[0], current_user=principal)
            assert invalid.value.status_code == 404
            assert db.engine.sync_engine.pool.checkedout() == 0
