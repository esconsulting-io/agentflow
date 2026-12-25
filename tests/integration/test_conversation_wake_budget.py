"""Durable interim-wake allowance across publication rollback, concurrency and upgrade."""

import asyncio
from functools import partial
import importlib
from types import SimpleNamespace
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import pytest_asyncio
import sqlalchemy as sa
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from agentflow_core.batch.wake_throttle import increment_conversation_wake_count_in_session
from agentflow_core.utils.db_session import write_scope

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest_asyncio.fixture
async def wake_schema(owned_database_url):
    schema = f"wake_{uuid4().hex}"
    engine = create_async_engine(
        owned_database_url.replace("postgresql://", "postgresql+asyncpg://", 1),
        pool_size=3,
        max_overflow=0,
        connect_args={"server_settings": {"search_path": schema}},
    )
    async with engine.begin() as conn:
        await conn.execute(sa.text(f'CREATE SCHEMA "{schema}"'))
        await conn.execute(sa.text("CREATE TABLE conversations(id varchar(255) PRIMARY KEY)"))
        await conn.execute(
            sa.text("""
            CREATE TABLE conversation_parts
                (LIKE public.conversation_parts INCLUDING DEFAULTS INCLUDING GENERATED INCLUDING CONSTRAINTS)
        """)
        )
        await conn.execute(sa.text("CREATE TABLE batch_jobs(id text, metadata jsonb, created_at timestamptz)"))
        await conn.execute(sa.text("INSERT INTO conversations VALUES('recent'),('sustained'),('quiet')"))
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def upgrade():
        def apply(sync):
            with Operations.context(MigrationContext.configure(sync)):
                importlib.import_module("agentflow_core.migrations.versions.0391_conversation_wake_budget").upgrade()

        async with engine.begin() as conn:
            await conn.run_sync(apply)

    try:
        yield sessions, upgrade
    finally:
        async with engine.begin() as conn:
            await conn.execute(sa.text(f'DROP SCHEMA "{schema}" CASCADE'))
        await engine.dispose()


async def test_upgrade_preserves_active_bursts_for_child_and_chain_limits(wake_schema):
    sessions, upgrade = wake_schema
    async with sessions() as session:
        # Two recent messages after a real idle gap; last month's history must
        # not consume this burst. A sustained older burst is already at the cap.
        await session.execute(
            sa.text("""
            INSERT INTO conversation_parts(id,conversation_id,part_type,seq,started_at,extra_metadata)
            SELECT id,conversation_id,'agent_text',row_number() OVER(),sent_at,metadata FROM (
            SELECT 'recent-old-'||n AS id,'recent' AS conversation_id,
                timezone('UTC',clock_timestamp())-interval '30 days' AS sent_at,
                '{"message_kind":"child_agent_message","message_direction":"to_parent"}'::jsonb AS metadata
            FROM generate_series(1,80) n
            UNION ALL SELECT 'recent-new-'||n,'recent',timezone('UTC',clock_timestamp())-n*interval '1 minute',
                '{"message_kind":"child_agent_message","message_direction":"to_parent"}'::jsonb
            FROM generate_series(1,2) n
            UNION ALL SELECT 'sustained-'||n,'sustained',timezone('UTC',clock_timestamp())-n*interval '1 minute',
                '{"message_kind":"child_agent_message","message_direction":"to_parent"}'::jsonb
            FROM generate_series(1,70) n
            UNION ALL SELECT 'quiet','quiet',timezone('UTC',clock_timestamp())-interval '1 hour',
                '{"message_kind":"child_agent_message","message_direction":"to_parent"}'::jsonb
            ) publications
        """)
        )
        await session.execute(
            sa.text("""
            INSERT INTO batch_jobs VALUES
                ('m1','{"operation":"agent_message_wake","config":{"conversation_id":"recent","wake_chain_id":"chain"}}',
                 clock_timestamp()-interval '4 minutes')
        """)
        )
        await session.commit()
    await upgrade()
    async with sessions() as session:
        rows = dict(
            (
                await session.execute(
                    sa.text("SELECT conversation_id,wake_count FROM conversation_wake_budgets WHERE chain_id=''")
                )
            ).all()
        )
        assert (
            await increment_conversation_wake_count_in_session(session, conversation_id="recent", chain_id="chain") == 2
        )
        assert rows == {"recent": 2, "sustained": 70}
        assert await increment_conversation_wake_count_in_session(session, conversation_id="recent") == 3
        assert await increment_conversation_wake_count_in_session(session, conversation_id="sustained") == 71
        await session.rollback()


async def test_counter_reservations_rollback_and_serialize_across_publishers(wake_schema, monkeypatch):
    from agentflow_core.workers import scheduled_job_handlers

    sessions, upgrade = wake_schema
    await upgrade()
    async with sessions() as session:
        assert await increment_conversation_wake_count_in_session(session, conversation_id="recent") == 1
        await session.commit()
    # Publication failed after the reservation. Both an increment and its expiry
    # update must roll back rather than leaking quota or requiring Redis repair.
    async with sessions() as session:
        before = (
            await session.execute(
                sa.text("SELECT wake_count,expires_at FROM conversation_wake_budgets WHERE conversation_id='recent'")
            )
        ).one()
        assert await increment_conversation_wake_count_in_session(session, conversation_id="recent") == 2
        await session.rollback()
        assert (
            await session.execute(
                sa.text("SELECT wake_count,expires_at FROM conversation_wake_budgets WHERE conversation_id='recent'")
            )
        ).one() == before

    async def publish():
        async with sessions() as session:
            count = await increment_conversation_wake_count_in_session(session, conversation_id="recent")
            await session.commit()
            return count

    assert sorted(await asyncio.gather(publish(), publish(), publish())) == [2, 3, 4]
    async with sessions() as session:
        assert await increment_conversation_wake_count_in_session(session, conversation_id="quiet") == 1
        await session.execute(
            sa.text("""
            UPDATE conversation_wake_budgets SET expires_at=clock_timestamp()-interval '1 second'
            WHERE conversation_id='recent'
        """)
        )
        await session.commit()
    # The reaper's owned transaction opens on this test's engine instead of the tenant registry.
    monkeypatch.setattr(
        scheduled_job_handlers,
        "tenant_write_scope",
        partial(write_scope, SimpleNamespace(async_session_factory=sessions)),
    )
    assert await scheduled_job_handlers.handle_conversation_wake_budget_reaper("tenant", {}) == {"deleted_budgets": 1}
    async with sessions() as session:
        assert await increment_conversation_wake_count_in_session(session, conversation_id="recent") == 1
        assert await increment_conversation_wake_count_in_session(session, conversation_id="quiet") == 2
        await session.commit()
