"""Label projections preserve main-agent invariants, overrides, ordering, and single-agent reads."""

from contextlib import asynccontextmanager
import json
from uuid import uuid4

from fastapi import HTTPException
import pytest
from sqlalchemy import event, text

from app.endpoints import tenant_settings
from framework.agents import database_registry
from framework.agents.registry_errors import AgentRegistryUnavailable
from framework.services import tenant_config_service
from tests.integration.test_settings_catalog_read_leases import catalog_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.regression]


@asynccontextmanager
async def display_fixture(monkeypatch, count):
    async with catalog_fixture(monkeypatch, 0) as (db, unused_ids, body, principal, suffix):
        ids = [str(uuid4()) for _ in range(count)]
        names = [f"Projection{suffix}Agent{i}" for i in range(count)]

        async def database():
            return db

        for module in (database_registry, tenant_settings, tenant_config_service):
            monkeypatch.setattr(module, "get_database", database)
        monkeypatch.setattr(database_registry, "MAIN_AGENT_NAME", names[0])
        registry = database_registry.DatabaseBackedRegistry()
        registry._name_to_id_cache[registry._tenant_key()] = {}
        monkeypatch.setattr(tenant_settings, "get_agent_registry", lambda: registry)
        metadata = {"label": "Display label", "unused": "large runtime metadata " * 4096}
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO agents (id,name,is_system_agent,is_active,extra_metadata,updated_at) "
                    "VALUES (:id,:name,false,true,CAST(:metadata AS jsonb),timestamp '2020-01-01' "
                    "+ :i * interval '1 second')"
                ),
                [
                    {"id": ident, "name": names[i], "metadata": json.dumps(metadata), "i": i}
                    for i, ident in enumerate(ids)
                ],
            )
            await session.execute(
                text("UPDATE tenant_config SET agent_display_names=agent_display_names || CAST(:v AS jsonb)"),
                {"v": json.dumps({names[0]: "My custom name"})},
            )
            await session.commit()
        try:
            yield db, registry, ids, names
        finally:
            async with db.async_session_factory() as session:
                await session.execute(text("DELETE FROM agents WHERE id=ANY(:ids)"), {"ids": ids})
                await session.execute(
                    text("UPDATE tenant_config SET agent_display_names=agent_display_names - :name"), {"name": names[0]}
                )
                await session.commit()


@pytest.mark.parametrize("count", [1, 50])
async def test_display_name_list_and_single_read_project_only_labels(monkeypatch, count):
    async with display_fixture(monkeypatch, count) as (db, registry, ids, names):
        leases = []
        queries = []
        selected_ids = set()

        def query(conn, cursor, statement, parameters, context, executemany):
            queries.append(statement)
            if "WITH readiness AS" in statement:
                columns = [field[0] for field in cursor.description]
                assert set(columns) == {"id", "name", "label", "main_active"}
                selected_ids.update(row[columns.index("id")] for row in cursor._rows)

        def checkout(*args):
            leases.append(1)

        event.listen(db.engine.sync_engine, "after_cursor_execute", query)
        event.listen(db.engine.sync_engine, "checkout", checkout)
        try:
            response = await tenant_settings.list_tenant_agent_display_name_settings()
            own = [r.model_dump() for r in response.agents if r.id in ids]
            assert own == [
                {
                    "id": ids[i],
                    "name": names[i],
                    "default_display_name": "Display label Agent",
                    "override_display_name": "My custom name" if i == 0 else None,
                }
                for i in reversed(range(count))
            ]
            assert len(queries) == 2 and len(leases) == 1
            queries.clear()
            leases.clear()
            selected_ids.clear()
            response = await tenant_settings.get_tenant_agent_display_name_setting(id=ids[0])
            assert response.model_dump() == own[-1]
            assert selected_ids == {ids[0]}
            assert len(queries) == 2 and len(leases) == 1
            assert db.engine.sync_engine.pool.checkedout() == 0
        finally:
            event.remove(db.engine.sync_engine, "after_cursor_execute", query)
            event.remove(db.engine.sync_engine, "checkout", checkout)
        with pytest.raises(HTTPException) as exc:
            await tenant_settings.get_tenant_agent_display_name_setting(id=str(uuid4()))
        assert exc.value.status_code == 404
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE agents SET is_active=false WHERE id=:id"), {"id": ids[0]})
            await session.commit()
        with pytest.raises(AgentRegistryUnavailable, match="missing or inactive"):
            await tenant_settings.list_tenant_agent_display_name_settings()
        assert db.engine.sync_engine.pool.checkedout() == 0


async def test_single_read_of_an_id_postgres_cannot_store_is_not_found(monkeypatch):
    async with display_fixture(monkeypatch, 1) as (db, registry, ids, names):
        for agent_id in ("\x00", f"{ids[0]}\x00"):
            with pytest.raises(HTTPException) as exc:
                await tenant_settings.get_tenant_agent_display_name_setting(id=agent_id)
            assert exc.value.status_code == 404
            with pytest.raises(HTTPException) as exc:
                await tenant_settings._get_active_agent_display_name(agent_id)
            assert exc.value.status_code == 404
        assert db.engine.sync_engine.pool.checkedout() == 0


async def test_cold_display_name_read_initializes_the_tenant_before_its_read_lease(monkeypatch):
    from framework.bootstrap import tenant_bootstrap
    from framework.bootstrap.tenant_bootstrap import BootstrapResult

    async with display_fixture(monkeypatch, 1) as (db, registry, ids, names):
        registry._name_to_id_cache.clear()
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE agents SET is_active=false WHERE id=:id"), {"id": ids[0]})
            await session.commit()
        calls = []

        async def initialize(target):
            assert target is db
            assert db.engine.sync_engine.pool.checkedout() == 0
            calls.append(1)
            async with db.async_session_factory() as session:
                await session.execute(text("UPDATE agents SET is_active=true WHERE id=:id"), {"id": ids[0]})
                await session.commit()
            return BootstrapResult()

        monkeypatch.setattr(tenant_bootstrap, "bootstrap_tenant", initialize)
        cold = await tenant_settings.get_tenant_agent_display_name_setting(id=ids[0])
        warm = await tenant_settings.get_tenant_agent_display_name_setting(id=ids[0])
        assert (
            cold.model_dump()
            == warm.model_dump()
            == {
                "id": ids[0],
                "name": names[0],
                "default_display_name": "Display label Agent",
                "override_display_name": "My custom name",
            }
        )
        assert calls == [1]
        assert db.engine.sync_engine.pool.checkedout() == 0
