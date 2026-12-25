"""Toolkit settings exclude unrelated code while preserving whole-module visibility."""

from __future__ import annotations

from contextlib import asynccontextmanager
import json
import os
from uuid import uuid4

import pytest
from sqlalchemy import event, text

from agentflow_core.database.connection import parse_database_url
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.extensions import register_catalog_exposure_policy
from agentflow_core.extensions.contributions import extension_contribution_registry
from agentflow_core.tools import customer_toolkit_service as service, tool_service

pytestmark = [pytest.mark.integration, pytest.mark.database]


@asynccontextmanager
async def toolkit_fixture(monkeypatch, noise):
    db = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await db.initialize()
    assert db.engine is not None
    suffix = uuid4().hex[:12]
    ids = [uuid4() for _ in range(noise + 4)]
    names = [f"projection_{suffix}_{i}" for i in range(4)]
    modules = [f"mixed-{suffix}", f"mixed-{suffix}", f"safe-{suffix}", f"inactive-{suffix}"]
    metadata = [
        {"module_name": module, "module_sha256": "sha", "module_s3_key": "key", "version": 3} for module in modules
    ]

    async def database():
        return db

    monkeypatch.setattr(service, "get_database", database)
    monkeypatch.setattr(tool_service, "get_database", database)
    try:
        async with db.async_session_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO tools (id,name,description,source,is_public,archived_at,function_code,"
                    "configuration,extra_metadata,created_at) "
                    "VALUES (:id,:name,'Fixture',:source,true,CASE WHEN :active THEN NULL ELSE now() END,:code,"
                    "CAST(:configuration AS jsonb),"
                    "CAST(:metadata AS jsonb), "
                    "timestamp '2020-01-01' + :ordinal * interval '1 second')"
                ),
                [
                    {
                        "id": ident,
                        "name": names[i] if i < 4 else f"noise_{suffix}_{i}",
                        "source": "toolkit" if i < 4 else "custom",
                        "active": i != 3,
                        "code": "unused code " * 1024,
                        "configuration": json.dumps({"export_name": names[i]} if i < 4 else {}),
                        "metadata": json.dumps(metadata[i]) if i < 4 else "{}",
                        "ordinal": i,
                    }
                    for i, ident in enumerate(ids)
                ],
            )
            await session.commit()
        yield db, ids, names, metadata
    finally:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM tools WHERE id = ANY(:ids)"), {"ids": ids})
            await session.commit()
        await db.close()


@pytest.mark.parametrize("noise", [0, 2001])
async def test_toolkit_catalog_reads_metadata_and_export_name_in_one_lease_and_hides_whole_modules(monkeypatch, noise):
    async with toolkit_fixture(monkeypatch, noise) as (db, ids, names, metadata):
        queries = []
        leases = []
        selected_ids = set()

        def query(conn, cursor, statement, parameters, context, executemany):
            queries.append(statement)
            selected_ids.update(row[0] for row in cursor._rows)

        def checkout(*args):
            leases.append(1)

        event.listen(db.engine.sync_engine, "after_cursor_execute", query)
        event.listen(db.engine.sync_engine, "checkout", checkout)
        try:
            actual = await service.list_customer_toolkits()
            own = [entry for entry in actual if entry["module_name"] in {m["module_name"] for m in metadata}]
            assert own == [
                {
                    "module_name": metadata[0]["module_name"],
                    "sha256": "sha",
                    "s3_key": "key",
                    "tools": [
                        {"id": str(ids[i]), "name": names[i], "export_name": names[i], "revision": 3} for i in (1, 0)
                    ],
                },
                {
                    "module_name": metadata[2]["module_name"],
                    "sha256": "sha",
                    "s3_key": "key",
                    "tools": [{"id": str(ids[2]), "name": names[2], "export_name": names[2], "revision": 3}],
                },
            ]
            assert len(queries) == len(leases) == 1
            assert "function_code" not in queries[0]
            assert queries[0].count("configuration") == 1
            assert "configuration->>'export_name'" in queries[0]
            assert selected_ids.intersection(str(ident) for ident in ids) == {str(ident) for ident in ids[:3]}
            assert db.engine.sync_engine.pool.checkedout() == 0
        finally:
            event.remove(db.engine.sync_engine, "after_cursor_execute", query)
            event.remove(db.engine.sync_engine, "checkout", checkout)
        snapshot = extension_contribution_registry.snapshot()
        try:
            register_catalog_exposure_policy(f"test.{names[1]}", hidden_tools={names[1]})
            filtered = await service.list_customer_toolkits()
            assert [entry for entry in filtered if entry["module_name"] in {m["module_name"] for m in metadata}] == own[
                1:
            ]
        finally:
            extension_contribution_registry.restore(snapshot)


async def test_toolkit_catalog_rejects_missing_module_identity(monkeypatch):
    async with toolkit_fixture(monkeypatch, 0) as (db, ids, names, metadata):
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE tools SET extra_metadata='{}' WHERE id=:id"), {"id": ids[0]})
            await session.commit()
        with pytest.raises(
            service.CustomerToolkitError, match=f"Toolkit tool '{names[0]}' is missing canonical module_name metadata"
        ):
            await service.list_customer_toolkits()
        assert db.engine.sync_engine.pool.checkedout() == 0
