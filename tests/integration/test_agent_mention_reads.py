"""Autocomplete authorizes fresh metadata without holding a connection during provider work."""

import asyncio
import json
from uuid import uuid4

from fastapi import Request
from pydantic import ValidationError
import pytest
from sqlalchemy import event, text

from agentflow_core.agents.agent_factory import AgentFactory
from agentflow_core.app.api_errors import ApiError
from agentflow_core.app.endpoints import mention_types
from agentflow_core.database.connection import get_database
from agentflow_core.database.migration_models import Agent, MentionTypeAvailabilityModel, MentionTypeModel
from agentflow_core.mentions import catalog
from agentflow_core.mentions.models import MentionDefinition
from agentflow_core.mentions.store import MentionTypeStore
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

    def validate(**fields):
        # Each custom mention row is validated into its model only after the read session is returned.
        assert engine.pool.checkedout() == 0, "Mention model validation retained the connection"
        return MentionDefinition(**fields)

    monkeypatch.setattr(catalog, "MentionDefinition", validate)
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

    async def request(mention_type_id=str(ids[0])):
        return await mention_types.search_agent_mention_type_options(
            Request({"type": "http", "method": "GET", "path": "/", "headers": []}),
            agent_id=agent_id,
            mention_type_id=mention_type_id,
            current_user=principal,
            credentials=None,
            q="Fixture",
            limit=10,
        )

    event.listen(engine, "before_cursor_execute", query)
    event.listen(engine, "checkout", checkout)
    try:
        for count in (1, 10, 50):
            async with db.async_session_factory() as session:
                await session.execute(
                    text(
                        "UPDATE mention_types SET archived_at=CASE WHEN id=ANY(:active) THEN NULL ELSE now() END "
                        "WHERE id=ANY(:ids)"
                    ),
                    {"active": ids[:count], "ids": ids},
                )
                await session.execute(
                    text("UPDATE agents SET extra_metadata=CAST(:m AS json) WHERE id=:id"),
                    {"id": agent_id, "m": json.dumps({"mention_type_keys": keys[:count]})},
                )
                await session.commit()
            queries.clear()
            checkouts.clear()
            options = await request()
            assert len(options) == 1 and options[0].id == "fixture"
            # The agent, the catalog rows, their availability, and the agent's selection, on one lease.
            assert len(queries) == 4 and len(checkouts) == 1
            assert all(sql.lstrip().upper().startswith("SELECT") for sql in queries)
            assert engine.pool.checkedout() == 0

        # A concurrent atomic edit cannot mix definition rows with new availability.
        read, release = asyncio.Event(), asyncio.Event()
        original_rows = MentionTypeStore.list_db_mention_types

        async def pause_rows(store, *, session=None):
            rows = await original_rows(store, session=session)
            read.set()
            await release.wait()
            return rows

        with monkeypatch.context() as patch:
            patch.setattr(MentionTypeStore, "list_db_mention_types", pause_rows)
            pending = asyncio.create_task(request())
            try:
                await asyncio.wait_for(read.wait(), timeout=5)
                async with db.async_session_factory() as session:
                    await session.execute(text("UPDATE mention_types SET label='Edited' WHERE id=:id"), {"id": ids[0]})
                    session.add(MentionTypeAvailabilityModel(mention_type_key=keys[0], available=False))
                    await session.commit()
                release.set()
                assert (await asyncio.wait_for(pending, timeout=5))[0].id == "fixture"
            finally:
                release.set()
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        with pytest.raises(ApiError) as error:
            await request()
        assert (error.value.status_code, error.value.code) == (409, "mention_type_unavailable")
        async with db.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM mention_type_availability WHERE mention_type_key=:key"), {"key": keys[0]}
            )
            await session.execute(
                text("UPDATE agents SET extra_metadata=CAST(:m AS json) WHERE id=:id"),
                {"id": agent_id, "m": json.dumps({"mention_type_keys": []})},
            )
            await session.commit()
        with pytest.raises(ApiError) as error:
            await request()
        assert (error.value.status_code, error.value.code) == (409, "mention_type_not_assigned")
        async with db.async_session_factory() as session:
            await session.execute(text("UPDATE agents SET archived_at = now() WHERE id=:id"), {"id": agent_id})
            await session.commit()
        with pytest.raises(ApiError) as error:
            await request()
        assert (error.value.status_code, error.value.code) == (404, "agent_not_found")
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
    """Only the requested row decides 404 or 409; the single-lease read does not validate the others first."""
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
        session.add(MentionTypeAvailabilityModel(mention_type_key=disabled_key, available=False))
        await session.commit()

    async def request(mention_type_id):
        return await mention_types.search_agent_mention_type_options(
            Request({"type": "http", "method": "GET", "path": "/", "headers": []}),
            agent_id=agent_id,
            mention_type_id=mention_type_id,
            current_user=principal,
            credentials=None,
            q="Fixture",
            limit=10,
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
        for identity, expected in (
            (str(uuid4()), (404, "mention_type_not_found")),
            (str(disabled), (409, "mention_type_unavailable")),
        ):
            queries.clear()
            checkouts.clear()
            with pytest.raises(ApiError) as error:
                await request(identity)
            assert (error.value.status_code, error.value.code) == expected, identity
            assert len(queries) == 4 and len(checkouts) == 1
        # The requested malformed row fails loudly.
        with pytest.raises(ValidationError):
            await request(str(bad))
        assert engine.pool.checkedout() == 0
    finally:
        event.remove(engine, "before_cursor_execute", query)
        event.remove(engine, "checkout", checkout)


async def test_deleted_mention_type_is_hidden_from_readers_and_its_key_can_be_created_again(
    _legacy_lifecycle_database, processing_tenant
):
    """Fails when a mention type archived by delete still reaches a reader, when its key cannot be created again,
    or when the legacy ``is_active`` stops following ``archived_at`` (CQ-093)."""
    db = await get_database()
    key = f"archived_{uuid4().hex[:12]}"

    async def readers() -> tuple[bool, bool, bool]:
        return (
            await MentionTypeStore(db).get_db_mention_type(key=key) is not None,
            key in {row["key"] for row in await MentionTypeStore(db).list_db_mention_types()},
            key in {item.key for item in await catalog.list_mention_types(db, include_unavailable=True)},
        )

    async def stored() -> list[tuple[bool, bool]]:
        async with db.async_session_factory() as session:
            rows = await session.execute(
                text("SELECT archived_at IS NULL, is_active FROM mention_types WHERE key=:key ORDER BY created_at"),
                {"key": key},
            )
            return [tuple(row) for row in rows]

    first = await MentionTypeStore(db).create_db_mention_type(
        key=key, label="First", created_by_user_id=None, agent_ids=[]
    )
    assert await readers() == (True, True, True)
    assert await MentionTypeStore(db).update_db_mention_type(first["id"], label="Renamed") is not None

    assert await MentionTypeStore(db).delete_db_mention_type(first["id"]) is True
    assert await readers() == (False, False, False)
    assert await MentionTypeStore(db).get_db_mention_type(id=first["id"]) is None
    assert await MentionTypeStore(db).update_db_mention_type(first["id"], label="Ghost") is None
    assert await MentionTypeStore(db).delete_db_mention_type(first["id"]) is False
    assert await stored() == [(False, False)]

    second = await MentionTypeStore(db).create_db_mention_type(
        key=key, label="Second", created_by_user_id=None, agent_ids=[]
    )
    assert second["id"] != first["id"]
    assert await readers() == (True, True, True)
    assert (await MentionTypeStore(db).get_db_mention_type(key=key) or {})["label"] == "Second"
    assert await stored() == [(False, False), (True, True)]
