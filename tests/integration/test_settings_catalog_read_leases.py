"""Catalog reads keep SQL bounded, reuse a lease, and preserve detail content."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import json
import os
from uuid import UUID, uuid4

import pytest
from sqlalchemy import event, text

from app.endpoints import artifact_types, mcp, skills
from framework.artifacts.catalog import get_artifact
from framework.context.tool_context import get_auth_principal, set_auth_principal
from framework.database.connection import parse_database_url, set_current_tenant
from framework.database.postgresql import PostgreSQLDatabase
from framework.mcp import service as mcp_service
from framework.skills import get_skill
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]


@asynccontextmanager
async def catalog_fixture(monkeypatch, count):
    db = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await db.initialize()
    assert db.engine is not None
    suffix = uuid4().hex[:12]
    ids = [uuid4() for _ in range(count)]
    body = "Teaching instructions " * 4096
    agent_id = str(uuid4())
    principal = authenticated_principal_fixture(user_id="auth0|catalog-fixture", tenant_name=os.environ["TENANT"])

    async def database():
        return db

    async def permitted(*args, **kwargs):
        assert db.engine.sync_engine.pool.checkedout() == 0
        return True

    for module in (skills, artifact_types, mcp, mcp_service):
        monkeypatch.setattr(module, "get_database", database)
    monkeypatch.setattr(skills, "is_tenant_admin_principal", permitted)
    monkeypatch.setattr(skills, "_require_skill_admin", permitted)
    monkeypatch.setattr(artifact_types, "_require_artifact_type_admin", permitted)
    monkeypatch.setattr(mcp, "_require_mcp_admin", permitted)
    set_current_tenant(os.environ["TENANT"])
    try:
        async with db.async_session_factory() as session:
            await session.execute(
                text("INSERT INTO agents (id,name,is_system_agent,is_active) VALUES (:id,:name,false,true)"),
                {"id": agent_id, "name": suffix},
            )
            for index, ident in enumerate(ids):
                name = f"catalog_{suffix}_{index:03}"
                args = {"id": ident, "name": name, "body": body}
                await session.execute(
                    text(
                        "INSERT INTO skills (id,name,description,body,is_active) "
                        "VALUES (:id,:name,'Fixture',:body,true)"
                    ),
                    args,
                )
                await session.execute(
                    text(
                        "INSERT INTO skill_files (skill_id,path,content) VALUES "
                        "(:id,'references/guide.md','é'),(:id,'SKILL.md','excluded')"
                    ),
                    args,
                )
                await session.execute(
                    text(
                        "INSERT INTO artifacts (id,name,description,body,label,is_active) VALUES "
                        "(:id,:name,'Fixture',:body,'Fixture',true)"
                    ),
                    args,
                )
                await session.execute(
                    text("INSERT INTO agent_skills (agent_id,skill_id,is_active) VALUES (:agent,:id,true)"),
                    {"id": ident, "agent": agent_id},
                )
                await session.execute(
                    text("INSERT INTO agent_artifacts (agent_id,artifact_id,is_active) VALUES (:agent,:id,true)"),
                    {"id": ident, "agent": agent_id},
                )
                await session.execute(
                    text(
                        "INSERT INTO mcp_servers "
                        "(id,name,display_name,endpoint_url,allowed_credential_scopes,default_credential_scope) VALUES (:id,:name,'Fixture','https://fixture.example/mcp',ARRAY['tenant'],'tenant')"
                    ),
                    args,
                )
                await session.execute(
                    text(
                        "INSERT INTO mcp_credentials (id,server_id,credential_scope,auth_type) "
                        "VALUES (:credential,:id,'tenant','none')"
                    ),
                    {"credential": uuid4(), "id": ident},
                )
            await session.commit()
        yield db, [str(ident) for ident in ids], body, principal, suffix
    finally:
        async with db.async_session_factory() as session:
            for table in ("skills", "artifacts", "mcp_servers"):
                await session.execute(text(f"DELETE FROM {table} WHERE id = ANY(:ids)"), {"ids": ids})
            await session.execute(text("DELETE FROM agents WHERE id=:id"), {"id": agent_id})
            await session.commit()
        set_current_tenant(None)
        await db.close()


@pytest.mark.parametrize("count", [1, 50])
@pytest.mark.parametrize("kind,sql_count", [("skills", 4), ("artifacts", 4), ("mcp", 3), ("connections", 2)])
async def test_catalog_metadata_uses_one_read_lease_and_preserves_rows(monkeypatch, count, kind, sql_count):
    async with catalog_fixture(monkeypatch, count) as (db, ids, body, principal, agent_name):
        statements = []
        checkouts = []
        checkins = []

        def query(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        def checkout(*args):
            checkouts.append(1)

        def checkin(*args):
            checkins.append(1)

        assert db.engine is not None
        engine = db.engine.sync_engine
        module, symbol = {
            "skills": (skills, "_summary_values"),
            "artifacts": (artifact_types, "_spec_to_dict"),
            "mcp": (mcp, "_server_response"),
            "connections": (mcp, "McpConnectionResponse"),
        }[kind]
        original_response = getattr(module, symbol)

        def detached_response(*args, **kwargs):
            assert engine.pool.checkedout() == 0
            return original_response(*args, **kwargs)

        monkeypatch.setattr(module, symbol, detached_response)
        event.listen(engine, "before_cursor_execute", query)
        event.listen(engine, "checkout", checkout)
        event.listen(engine, "checkin", checkin)
        try:
            if kind == "skills":
                result = [
                    row.model_dump(exclude_unset=True)
                    for row in await skills.list_catalog_skills(include_files=True, current_user=principal)
                ]
            elif kind == "artifacts":
                result = await artifact_types.get_artifact_types(current_user=principal)
            elif kind == "mcp":
                result = [row.model_dump() for row in await mcp.list_mcp_servers(current_user=principal)]
            else:
                result = [row.model_dump() for row in await mcp.list_mcp_connections(current_user=principal)]
            own = [row for row in result if row["id"] in ids]
            assert len(own) == count
            assert {row["id"] for row in own} == set(ids)
            assert len(statements) == sql_count
            ownership_queries = [statement for statement in statements if "AS receipts" in statement]
            assert len(ownership_queries) == (1 if kind in {"skills", "artifacts"} else 0)
            assert len(checkouts) == len(checkins) == 1
            assert all(statement.lstrip().upper().startswith("SELECT") for statement in statements)
            assert all("body" not in row for row in own)
            if kind == "skills":
                assert all(row["files"] == [{"path": "references/guide.md", "size": 2}] for row in own)
            if kind == "skills":
                assert all([agent["name"] for agent in row["agents"]] == [agent_name] for row in own)
            if kind == "artifacts":
                assert all(row["agents"] == [agent_name] for row in own)
            if kind == "artifacts":
                assert "icon, body," not in statements[0]  # No discarded TOAST body transfer.
            if kind == "connections":
                assert all(row["credential"] is None for row in own)
            if kind == "mcp":
                assert all(row["imported_tool_count"] == 0 for row in own)
                assert all(row["credentials"][0]["auth_type"] == "none" for row in own)
        finally:
            event.remove(engine, "before_cursor_execute", query)
            event.remove(engine, "checkout", checkout)
            event.remove(engine, "checkin", checkin)
        if kind == "artifacts":
            detail = await get_artifact(db, ids[0])
            assert detail.body == body
        if kind not in {"skills", "artifacts"}:
            return
        owner = {"provider": "external", "scope_type": "hq", "scope_id": "owned"}
        malformed = {**owner, "provider": "\t"}
        controls = [uuid4(), uuid4()]
        previous_principal = get_auth_principal()
        scoped_principal = authenticated_principal_fixture(
            user_id=principal.user_id,
            tenant_name=os.environ["TENANT"],
            runtime_provider="external",
            runtime_scope_path=({"provider": "external", "scopeType": "hq", "scopeId": "owned"},),
        )
        try:
            async with db.async_session_factory() as session, session.begin():
                await session.execute(
                    text(f"UPDATE {kind} SET owner_scope=CAST(:owner AS jsonb) WHERE id=CAST(:id AS uuid)"),
                    {"owner": json.dumps(malformed), "id": ids[0]},
                )
                assert (
                    await session.execute(
                        text(
                            "SELECT convalidated FROM pg_constraint WHERE conname=:name "
                            "AND conrelid=CAST(:table AS regclass)"
                        ),
                        {"name": f"ck_{kind}_owner_scope", "table": kind},
                    )
                ).scalar_one() is True
                for index, ident in enumerate(controls):
                    if kind == "skills":
                        statement = (
                            "INSERT INTO skills(id,name,description,body,is_active,owner_scope) "
                            "VALUES(:id,:name,'Fixture',:body,true,CAST(:owner AS jsonb))"
                        )
                    else:
                        statement = (
                            "INSERT INTO artifacts(id,name,description,body,label,is_active,owner_scope) "
                            "VALUES(:id,:name,'Fixture',:body,'Fixture',true,CAST(:owner AS jsonb))"
                        )
                    await session.execute(
                        text(statement),
                        {
                            "id": ident,
                            "name": f"control_{agent_name}_{index}",
                            "body": body,
                            "owner": json.dumps(owner) if index == 0 else None,
                        },
                    )
            set_auth_principal(scoped_principal)
            statements.clear()
            checkouts.clear()
            checkins.clear()
            event.listen(engine, "before_cursor_execute", query)
            event.listen(engine, "checkout", checkout)
            event.listen(engine, "checkin", checkin)
            try:
                result = (
                    [
                        row.model_dump(exclude_unset=True)
                        for row in await skills.list_catalog_skills(include_files=True, current_user=scoped_principal)
                    ]
                    if kind == "skills"
                    else await artifact_types.get_artifact_types(current_user=scoped_principal)
                )
                own_ids = set(ids) | {str(ident) for ident in controls}
                assert {row["id"] for row in result if row["id"] in own_ids} == own_ids - {ids[0]}
                assert len(statements) == sql_count
                assert len(checkouts) == len(checkins) == 1
                assert len([sql for sql in statements if "AS receipts" in sql]) == 1
            finally:
                event.remove(engine, "before_cursor_execute", query)
                event.remove(engine, "checkout", checkout)
                event.remove(engine, "checkin", checkin)
            read = get_skill if kind == "skills" else get_artifact
            assert await read(db, ids[0]) is None
            assert await read(db, f"catalog_{agent_name}_000") is None
            assert (await read(db, str(controls[0]))).owner_scope.model_dump() == owner
            assert (await read(db, str(controls[1]))).owner_scope is None
            set_auth_principal(
                authenticated_principal_fixture(
                    user_id=principal.user_id,
                    tenant_name=os.environ["TENANT"],
                    runtime_provider="external",
                    runtime_scope_path=({"provider": "external", "scopeType": "hq", "scopeId": "sibling"},),
                )
            )
            assert await read(db, str(controls[0])) is None
            assert (await read(db, str(controls[1]))).owner_scope is None
            assert db.engine.sync_engine.pool.checkedout() == 0

            # The row snapshot can predate the authoritative ownership query.
            # Repair in the same read transaction after its cursor has fetched
            # the malformed snapshot, so only the fresh resolver sees the owner.
            repaired = []

            def repair_after_snapshot(conn, cursor, statement, parameters, context, executemany):
                if (
                    not repaired
                    and statement.startswith("SELECT")
                    and f"FROM {kind}" in statement
                    and "LIMIT 1" in statement
                ):
                    repaired.append(True)
                    conn.execute(
                        text(f"UPDATE {kind} SET owner_scope=CAST(:owner AS jsonb) WHERE id=CAST(:id AS uuid)"),
                        {"owner": json.dumps(owner), "id": ids[0]},
                    )

            set_auth_principal(scoped_principal)
            event.listen(engine, "after_cursor_execute", repair_after_snapshot)
            try:
                refreshed = await read(db, ids[0])
                assert repaired == [True]
                assert refreshed.owner_scope.model_dump() == owner
                assert db.engine.sync_engine.pool.checkedout() == 0
            finally:
                event.remove(engine, "after_cursor_execute", repair_after_snapshot)
        finally:
            set_auth_principal(previous_principal)
            async with db.async_session_factory() as session, session.begin():
                await session.execute(text(f"DELETE FROM {kind} WHERE id=ANY(:ids)"), {"ids": controls})


async def test_cancelled_catalog_releases_lease_and_next_read_reuses_socket(monkeypatch):
    async with catalog_fixture(monkeypatch, 1) as (db, ids, body, principal, agent_name):
        acquired = asyncio.Event()
        never = asyncio.Event()
        original = db.get_agent_refs_by_skill

        async def stalled(*args, **kwargs):
            acquired.set()
            await never.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(db, "get_agent_refs_by_skill", stalled)
        task = asyncio.create_task(skills.list_catalog_skills(current_user=principal))
        await asyncio.wait_for(acquired.wait(), 5)
        assert db.engine.sync_engine.pool.checkedout() == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert db.engine.sync_engine.pool.checkedout() == 0
        monkeypatch.setattr(db, "get_agent_refs_by_skill", original)
        opened = []

        def connect(*args):
            opened.append(1)

        event.listen(db.engine.sync_engine, "connect", connect)
        try:
            result = await skills.list_catalog_skills(current_user=principal)
            assert [agent.name for agent in next(row for row in result if row.id == ids[0]).agents] == [agent_name]
            assert opened == []
        finally:
            event.remove(db.engine.sync_engine, "connect", connect)


@pytest.mark.parametrize("count", [1, 50])
async def test_artifact_summaries_omit_renderer_payloads_and_preserve_editor_detail(monkeypatch, count):
    import json

    async with catalog_fixture(monkeypatch, count) as (db, ids, body, principal, _name):
        source = "<p>" + "Renderer source " * 4096 + "</p>"
        example = {"title": "Fixture", "content": "Example " * 4096}
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "UPDATE artifacts SET mdx_source=:source, example_data=CAST(:data AS jsonb), "
                    "supports_streaming=false, available=false WHERE id=ANY(:ids)"
                ),
                {
                    "source": source,
                    "data": json.dumps(example),
                    "ids": [UUID(ident) for ident in ids],
                },
            )
            await session.commit()
        statements, checkouts = [], []

        def query(_conn, _cursor, statement, *_args):
            statements.append(statement)

        def checkout(*_args):
            checkouts.append(1)

        engine = db.engine.sync_engine
        event.listen(engine, "before_cursor_execute", query)
        event.listen(engine, "checkout", checkout)
        try:
            summaries = await artifact_types.get_artifact_type_summaries(
                include_unavailable=True, current_user=principal
            )
            assert len(statements) == 3
            assert len(checkouts) == 1
            assert engine.pool.checkedout() == 0
            selected = [item.model_dump() for item in summaries if item.id in ids]
            assert len(selected) == count
            assert all(item["has_custom_renderer"] and not item["available"] for item in selected)
            assert all(item["agents"] == [_name] for item in selected)
            assert all(
                not ({"body", "render_spec", "example_content", "mdx_source", "example_data"} & item.keys())
                for item in selected
            )
            assert not any("example_data" in statement or "body" in statement for statement in statements)
            detail = await artifact_types.get_artifact_type_details(
                ids[0], include_unavailable=True, current_user=principal
            )
            assert detail["body"] == body
            assert detail["mdx_source"] == source
            assert detail["example_data"] == example
            assert detail["has_custom_renderer"] is True
            hidden = await artifact_types.get_artifact_type_summaries(current_user=principal)
            assert not ({item.id for item in hidden} & set(ids))
        finally:
            event.remove(engine, "before_cursor_execute", query)
            event.remove(engine, "checkout", checkout)


async def test_artifact_summary_renderer_flag_matches_the_full_list_for_every_definition_shape(monkeypatch):
    async with catalog_fixture(monkeypatch, 4) as (db, ids, _body, principal, _name):
        none_id, empty_mdx_id, mdx_id, render_spec_id = ids
        example = json.dumps({"title": "x"})
        async with db.async_session_factory() as session:
            for ident, source in ((empty_mdx_id, ""), (mdx_id, "<p>x</p>")):
                await session.execute(
                    text(
                        "UPDATE artifacts SET mdx_source=:source, example_data=CAST(:example AS jsonb), "
                        "supports_streaming=false WHERE id=:id"
                    ),
                    {"source": source, "example": example, "id": UUID(ident)},
                )
            await session.execute(
                text(
                    "UPDATE artifacts SET render_spec=CAST(:spec AS jsonb), example_content=CAST(:example AS jsonb), "
                    "supports_streaming=false WHERE id=:id"
                ),
                {"spec": json.dumps({"sections": []}), "example": example, "id": UUID(render_spec_id)},
            )
            await session.commit()
        summaries = await artifact_types.get_artifact_type_summaries(include_unavailable=True, current_user=principal)
        summary_flags = {item.id: item.has_custom_renderer for item in summaries if item.id in ids}
        full = await artifact_types.get_artifact_types(
            include_unavailable=True, include_archived=False, current_user=principal
        )
        full_flags = {item["id"]: item["has_custom_renderer"] for item in full if item["id"] in ids}
        assert full_flags == {none_id: False, empty_mdx_id: False, mdx_id: True, render_spec_id: True}
        assert summary_flags == full_flags
        ownership = ("origin", "editable", "owner_scope", "agents")
        summary_ownership = {
            item.id: tuple(item.model_dump()[key] for key in ownership) for item in summaries if item.id in ids
        }
        full_ownership = {item["id"]: tuple(item[key] for key in ownership) for item in full if item["id"] in ids}
        assert summary_ownership == full_ownership
