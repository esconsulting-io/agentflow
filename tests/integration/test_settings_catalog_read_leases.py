"""Catalog reads keep SQL bounded, reuse a lease, and preserve detail content."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import os
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from app.endpoints import artifact_types, mcp, skills
from framework.artifacts.catalog import get_artifact
from framework.database.connection import parse_database_url, set_current_tenant
from framework.database.postgresql import PostgreSQLDatabase
from framework.mcp import service as mcp_service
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
@pytest.mark.parametrize("kind,sql_count", [("skills", 3), ("artifacts", 2), ("mcp", 3), ("connections", 2)])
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
            "skills": (skills, "_skill_to_dict"),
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
                result = await skills.get_skills(include_files=True, current_user=principal)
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
            assert len(checkouts) == len(checkins) == 1
            assert all(statement.lstrip().upper().startswith("SELECT") for statement in statements)
            assert all("body" not in row for row in own)
            if kind == "skills":
                assert all(row["files"] == [{"path": "references/guide.md", "size": 2}] for row in own)
            if kind in {"skills", "artifacts"}:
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


async def test_cancelled_catalog_releases_lease_and_next_read_reuses_socket(monkeypatch):
    async with catalog_fixture(monkeypatch, 1) as (db, ids, body, principal, agent_name):
        acquired = asyncio.Event()
        never = asyncio.Event()
        original = db.get_agent_names_by_skill

        async def stalled(*args, **kwargs):
            acquired.set()
            await never.wait()
            return await original(*args, **kwargs)

        monkeypatch.setattr(db, "get_agent_names_by_skill", stalled)
        task = asyncio.create_task(skills.get_skills(current_user=principal))
        await asyncio.wait_for(acquired.wait(), 5)
        assert db.engine.sync_engine.pool.checkedout() == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert db.engine.sync_engine.pool.checkedout() == 0
        monkeypatch.setattr(db, "get_agent_names_by_skill", original)
        opened = []

        def connect(*args):
            opened.append(1)

        event.listen(db.engine.sync_engine, "connect", connect)
        try:
            result = await skills.get_skills(current_user=principal)
            assert next(row for row in result if row["id"] == ids[0])["agents"] == [agent_name]
            assert opened == []
        finally:
            event.remove(db.engine.sync_engine, "connect", connect)
