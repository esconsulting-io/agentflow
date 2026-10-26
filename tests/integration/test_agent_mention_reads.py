"""Autocomplete authorizes fresh metadata without holding a connection during provider work."""

import asyncio
import json
from uuid import uuid4

from fastapi import HTTPException, Request
from pydantic import ValidationError
import pytest
from sqlalchemy import event, text

from app.endpoints import mention_types
from framework.agents.agent_factory import AgentFactory
from framework.database.connection import get_database
from framework.database.migration_models import Agent, MentionTypeAvailabilityModel, MentionTypeModel
from framework.mentions import catalog
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]


async def test_autocomplete_has_bounded_fresh_snapshot_and_releases_lease(processing_tenant, monkeypatch):
    db = await get_database()
    agent_id = str(uuid4())
    ids = [uuid4() for _ in range(50)]
    keys = [f"autocomplete_{item.hex}" for item in ids]
    principal = authenticated_principal_fixture(user_id=f"auth0|{uuid4()}", tenant_name=processing_tenant)
    async with db.async_session_factory() as session:
        session.add(
            Agent(
                id=agent_id,
                name=f"Autocomplete{uuid4().hex}",
                is_system_agent=False,
                extra_metadata={"mention_type_keys": keys},
            )
        )
        session.add_all(
            [
                MentionTypeModel(
                    id=item,
                    key=key,
                    label="Original",
                    provider_key="static",
                    source_config={"options": [{"id": "fixture", "name": "Fixture option"}]},
                )
                for item, key in zip(ids, keys, strict=True)
            ]
        )
        await session.commit()

    async def forbidden_runtime(*_args, **_kwargs):
        raise AssertionError("Autocomplete hydrated an executable graph")

    monkeypatch.setattr(AgentFactory, "create_from_db", forbidden_runtime)
    engine = db.engine.sync_engine
    queries, checkouts = [], []
    original_projection = catalog._row_to_definition

    def project(row):
        assert engine.pool.checkedout() == 0, "Mention model validation retained the connection"
        return original_projection(row)

    monkeypatch.setattr(catalog, "_row_to_definition", project)
    original_search = mention_types.search_mentions

    async def search(definition, **kwargs):
        assert engine.pool.checkedout() == 0, "Provider work retained the connection"
        assert kwargs["context"].agent_id == agent_id
        return await original_search(definition, **kwargs)

    monkeypatch.setattr(mention_types, "search_mentions", search)

    def query(_conn, _cursor, statement, *_args):
        queries.append(statement)

    def checkout(*_args):
        checkouts.append(1)

    async def request(key=keys[0]):
        return await mention_types.search_agent_mention_type_options(
            Request({"type": "http", "method": "GET", "path": "/", "headers": []}),
            id=agent_id,
            id_or_key=key,
            q="Fixture",
            limit=10,
            current_user=principal,
            credentials=None,
        )

    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:
        for count in (1, 10, 50):
            async with db.async_session_factory() as session:
                await session.execute(
                    text("UPDATE mention_types SET is_active=(id=ANY(:active)) WHERE id=ANY(:ids)"),
                    {"active": ids[:count], "ids": ids},
                )
                await session.execute(
                    text("UPDATE agents SET extra_metadata=CAST(:m AS json) WHERE id=:id"),
                    {"id": agent_id, "m": json.dumps({"mention_type_keys": keys[:count]})},
                )
                await session.commit()
            for identity in (keys[0], str(ids[0]), str(ids[0]).upper(), ids[0].hex):
                queries.clear()
                checkouts.clear()
                options = await request(identity)
                assert len(options) == 1 and options[0]["id"] == "fixture"
                assert len(queries) == 3 and len(checkouts) == 1
                assert all(sql.lstrip().upper().startswith("SELECT") for sql in queries)
                assert engine.pool.checkedout() == 0

        # A concurrent atomic edit cannot mix definition rows with new availability.
        read, release = asyncio.Event(), asyncio.Event()
        original_rows = db.list_db_mention_types

        async def pause_rows(*, session=None):
            rows = await original_rows(session=session)
            read.set()
            await release.wait()
            return rows

        with monkeypatch.context() as patch:
            patch.setattr(db, "list_db_mention_types", pause_rows)
            pending = asyncio.create_task(request())
            try:
                await asyncio.wait_for(read.wait(), timeout=5)
                async with db.async_session_factory() as session:
                    await session.execute(text("UPDATE mention_types SET label='Edited' WHERE id=:id"), {"id": ids[0]})
                    session.add(MentionTypeAvailabilityModel(mention_type_key=keys[0], enabled=False))
                    await session.commit()
                release.set()
                assert (await asyncio.wait_for(pending, timeout=5))[0]["id"] == "fixture"
            finally:
                release.set()
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        with pytest.raises(HTTPException) as error:
            await request()
        assert error.value.status_code == 404
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM mention_type_availability WHERE mention_type_key=:key"), {"key": keys[0]}
            )
            await session.execute(
                text("UPDATE agents SET extra_metadata=CAST(:m AS json) WHERE id=:id"),
                {"id": agent_id, "m": json.dumps({"mention_type_keys": []})},
            )
            await session.commit()
        with pytest.raises(HTTPException) as error:
            await request()
        assert error.value.status_code == 404 and "for agent" in error.value.detail
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE agents SET extra_metadata=CAST(:m AS json) WHERE id=:id"),
                {"id": agent_id, "m": json.dumps({"mention_type_keys": ["missing_definition"]})},
            )
            await session.commit()
        with pytest.raises(HTTPException) as error:
            await request()
        assert error.value.status_code == 500 and "missing_definition" in error.value.detail
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE agents SET is_active=false WHERE id=:id"), {"id": agent_id})
            await session.commit()
        with pytest.raises(HTTPException) as error:
            await request()
        assert error.value.status_code == 404
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM agents WHERE id=:id"), {"id": agent_id})
            await session.execute(text("DELETE FROM mention_types WHERE id=ANY(:ids)"), {"ids": ids})
            await session.execute(
                text("DELETE FROM mention_type_availability WHERE mention_type_key=ANY(:keys)"), {"keys": keys}
            )
            await session.commit()


async def test_unknown_mention_type_is_not_found_despite_an_unrelated_malformed_row(processing_tenant):
    """Only the requested row decides 404; the single-lease read must not validate the others first."""
    db = await get_database()
    agent_id = str(uuid4())
    good, bad, disabled = uuid4(), uuid4(), uuid4()
    good_key, bad_key, disabled_key = f"good_{good.hex}", f"bad_{bad.hex}", f"off_{disabled.hex}"
    principal = authenticated_principal_fixture(user_id=f"auth0|{uuid4()}", tenant_name=processing_tenant)
    async with db.async_session_factory() as session:
        session.add(
            Agent(
                id=agent_id,
                name=f"Malformed{uuid4().hex}",
                is_system_agent=False,
                extra_metadata={"mention_type_keys": [good_key]},
            )
        )
        for item, key, drawer in (
            (good, good_key, {}),
            (bad, bad_key, {"kind": "bogus"}),
            (disabled, disabled_key, {}),
        ):
            session.add(
                MentionTypeModel(
                    id=item,
                    key=key,
                    label="Fixture",
                    provider_key="static",
                    source_config={"options": [{"id": "fixture", "name": "Fixture option"}]},
                    drawer_config=drawer,
                )
            )
        session.add(MentionTypeAvailabilityModel(mention_type_key=disabled_key, enabled=False))
        await session.commit()

    async def request(identity):
        return await mention_types.search_agent_mention_type_options(
            Request({"type": "http", "method": "GET", "path": "/", "headers": []}),
            id=agent_id,
            id_or_key=identity,
            q="Fixture",
            limit=10,
            current_user=principal,
            credentials=None,
        )

    engine = db.engine.sync_engine
    queries, checkouts = [], []

    def query(_conn, _cursor, statement, *_args):
        queries.append(statement)

    def checkout(*_args):
        checkouts.append(1)

    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:
        for identity in ("missing_key", str(uuid4()), disabled_key, str(disabled)):
            queries.clear()
            checkouts.clear()
            with pytest.raises(HTTPException) as error:
                await request(identity)
            assert error.value.status_code == 404, identity
            assert error.value.detail == f"Mention type '{identity}' not found."
            assert len(queries) == 3 and len(checkouts) == 1
        # A type that exists still fails on the malformed row, as it did before the single-lease read.
        for identity in (good_key, bad_key, str(bad)):
            with pytest.raises(ValidationError):
                await request(identity)
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)
