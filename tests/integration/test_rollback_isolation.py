"""Rollback scopes (tests/fixtures/session_database.py) never let one test's writes reach the next test.

Each test here drives scopes on a base of its own and compares the base's full content and sequence positions
with the prepared state, so a leak of any row in any table, or of any ``nextval``, fails it.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
import uuid

import asyncpg
import pytest
import pytest_asyncio
import sqlalchemy as sa

from agentflow_core.database.connection import get_async_session, tenant_context
from agentflow_core.tenant_discovery import build_tenant_database_url
from tests.fixtures import session_database
from tests.fixtures.session_database import (
    RollbackBase,
    RollbackIsolationError,
    create_rollback_base,
    drop_rollback_base,
    rollback_scope,
)

_SENTINEL = sa.text(
    "INSERT INTO llm_configurations (uuid, provider, created_by_user_id, updated_by_user_id, archived_at) "
    "VALUES (:uuid, 'openai', 'rollback-probe', 'rollback-probe', now()) RETURNING id"
)
_SENTINELS = sa.text("SELECT uuid FROM llm_configurations WHERE created_by_user_id = 'rollback-probe'")


async def _fingerprint(database: str) -> tuple[dict[str, str], dict[str, tuple[int | None, bool]]]:
    """An order-independent digest of every row of every table, and every sequence position, in ``database``."""
    connection = await asyncpg.connect(build_tenant_database_url(database))
    try:
        tables = await connection.fetch(
            "SELECT format('%I.%I', schemaname, tablename) AS name FROM pg_tables "
            "WHERE schemaname NOT IN ('pg_catalog', 'information_schema') ORDER BY 1"
        )
        digests = {}
        for table in tables:
            digests[table["name"]] = await connection.fetchval(
                f"SELECT coalesce(md5(string_agg(md5(t::text), '' ORDER BY md5(t::text))), '') FROM {table['name']} t"  # noqa: S608  # QRY-5[fixed-identifier]: names come from pg_tables via format('%I')
            )
        sequences = {
            row["name"]: (row["last_value"], row["is_called"])
            for row in await connection.fetch(
                "SELECT format('%I.%I', schemaname, sequencename) AS name, last_value, last_value IS NOT NULL "
                "AS is_called FROM pg_sequences ORDER BY 1"
            )
        }
        return digests, sequences
    finally:
        await connection.close()


@pytest_asyncio.fixture
async def base() -> AsyncIterator[RollbackBase]:
    base = await create_rollback_base()
    try:
        yield base
    finally:
        await drop_rollback_base(base)


async def _write_sentinel(marker: str) -> int:
    async with get_async_session() as session:
        sentinel_id = await session.scalar(_SENTINEL, {"uuid": marker})
        await session.commit()
    return sentinel_id


async def _sentinels() -> set[str]:
    async with get_async_session() as session:
        return set(await session.scalars(_SENTINELS))


def _tenant() -> str:
    return f"rollback-probe-{uuid.uuid4().hex[:12]}"


async def test_a_scope_sees_its_own_commits_and_the_next_scope_sees_only_the_prepared_base(base: RollbackBase):
    """Fails if a committed write or a sequence advance in one test is visible to a later test on the same base."""
    prepared = await _fingerprint(base.name)
    async with rollback_scope(base, _tenant()) as tenant, tenant_context(tenant):
        first_id = await _write_sentinel("first")
        second_id = await _write_sentinel("second")
        assert await _sentinels() == {"first", "second"}
        assert second_id == first_id + 1

    after_first = await _fingerprint(base.name)

    async with rollback_scope(base, _tenant()) as tenant, tenant_context(tenant):
        assert await _sentinels() == set()
        # The sequence restarts where the prepared base left it, so ids do not depend on test order.
        assert await _write_sentinel("third") == first_id

    assert after_first == await _fingerprint(base.name) == prepared


async def test_a_scope_whose_test_fails_leaves_the_base_clean_and_reusable(base: RollbackBase):
    """Fails if a test that errors after writing (failed setup or assertion) leaves its writes behind."""
    prepared = await _fingerprint(base.name)

    with pytest.raises(LookupError):
        async with rollback_scope(base, _tenant()) as tenant, tenant_context(tenant):
            await _write_sentinel("failed-setup")
            raise LookupError("setup failed after writing")

    assert not base.poisoned
    assert await _fingerprint(base.name) == prepared
    async with rollback_scope(base, _tenant()) as tenant, tenant_context(tenant):
        assert await _sentinels() == set()


async def test_a_scope_whose_outer_transaction_is_committed_fails_and_poisons_its_base(base: RollbackBase):
    """Fails if a raw COMMIT that ends the outer transaction goes unreported or its base is reused."""
    with pytest.raises(RollbackIsolationError, match="ended inside the test"):
        async with rollback_scope(base, _tenant()) as tenant, tenant_context(tenant):
            await _write_sentinel("escaped")
            async with get_async_session() as session:
                raw = (await (await session.connection()).get_raw_connection()).driver_connection
                await raw.execute("COMMIT")

    assert base.poisoned
    # The COMMIT really did reach the base, which is why the base is never reused.
    digests, _ = await _fingerprint(base.name)
    assert digests["public.llm_configurations"] != ""
    with pytest.raises(RollbackIsolationError, match="poisoned"):
        async with rollback_scope(base, _tenant()):
            pass


async def test_a_scope_whose_cleanup_fails_poisons_its_base(base: RollbackBase, monkeypatch: pytest.MonkeyPatch):
    """Fails if a base whose sequences were not put back is reused, which would make later ids order-dependent."""
    prepared = await _fingerprint(base.name)

    async def failing_restore(*_: object) -> None:
        raise ConnectionError("sequence restore failed")

    monkeypatch.setattr(session_database, "_restore_sequences", failing_restore)
    with pytest.raises(ConnectionError, match="sequence restore failed"):
        async with rollback_scope(base, _tenant()) as tenant, tenant_context(tenant):
            await _write_sentinel("unrestored")

    assert base.poisoned
    # The rows are rolled back but the sequence stays advanced, which is why the base is never reused.
    digests, sequences = await _fingerprint(base.name)
    assert digests == prepared[0]
    assert sequences != prepared[1]
    with pytest.raises(RollbackIsolationError, match="poisoned"):
        async with rollback_scope(base, _tenant()):
            pass


async def test_sessions_of_concurrent_tasks_take_turns_and_settings_end_with_each_session(base: RollbackBase):
    """Fails if concurrent sessions interleave SAVEPOINTs or a session's SET LOCAL reaches the next session."""
    async with rollback_scope(base, _tenant()) as tenant, tenant_context(tenant):
        async with get_async_session() as session:
            default_timeout = await session.scalar(sa.text("SHOW statement_timeout"))
        assert default_timeout != "1234ms"

        async def bounded_write(marker: str) -> None:
            async with get_async_session() as session:
                await session.execute(sa.text("SET LOCAL statement_timeout = '1234ms'"))
                await session.scalar(_SENTINEL, {"uuid": marker})
                await asyncio.sleep(0.05)
                await session.commit()

        await asyncio.gather(*(bounded_write(f"task-{index}") for index in range(4)))

        async with get_async_session() as session:
            assert await session.scalar(sa.text("SHOW statement_timeout")) == default_timeout
        assert await _sentinels() == {f"task-{index}" for index in range(4)}


async def test_a_second_connection_to_a_scoped_database_is_refused(base: RollbackBase):
    """Fails if a test can open its own connection to a scoped database, whose commits no rollback would undo."""
    async with rollback_scope(base, _tenant()) as tenant:
        with pytest.raises(RollbackIsolationError, match="second connection"):
            await asyncpg.connect(build_tenant_database_url(tenant))
    # Once the scope ends, the database is an ordinary provisioned database again.
    connection = await asyncpg.connect(build_tenant_database_url(base.name))
    await connection.close()
