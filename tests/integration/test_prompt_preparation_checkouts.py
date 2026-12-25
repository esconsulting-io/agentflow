"""Real bundled prompt preparation bounds checkouts without changing visible context."""

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
import os
import sys
import time
from unittest.mock import patch
from uuid import uuid4

import asyncpg.connection
import pytest
from sqlalchemy import event, text

from agentflow_core.context.tool_context import clear_context, set_memory_policy, set_skills, set_tools
from agentflow_core.database.connection import parse_database_url, tenant_context
from agentflow_core.database.migration_models import (
    Agent,
    AgentArtifacts,
    AgentKnowledgeBases,
    AgentSkills,
    ArtifactModel,
    KnowledgeBaseModel,
    Memory,
    SkillModel,
    WikiPage,
)
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.execution.runtime_partition import bound_scope_partition
from agentflow_core.memory_policy import MemoryPolicy
import agentflow_core.prompts  # noqa: F401 - discover the production builders
from agentflow_core.prompts.block_registry import PromptBlockRegistry, prompt_block_registry
from tests.fixtures.knowledge_bases import stored_config
from tests.fixtures.principals import canonical_test_user_id, set_full_context_fixture

pytestmark = [pytest.mark.integration, pytest.mark.database]
NAMES = [
    "available_skills",
    "available_artifacts",
    "available_knowledge_bases",
    "available_wiki",
    "user_memory",
    "company_context",
    "available_mention_types",
]


@dataclass
class PoolCounts:
    checkouts: int = 0
    connects: int = 0
    active: int = 0
    peak: int = 0
    statements: int = 0
    ownership_queries: int = 0
    type_introspections: int = 0

    def checkout(self, *_args):
        self.checkouts += 1
        self.active += 1
        self.peak = max(self.peak, self.active)

    def checkin(self, *_args):
        self.active -= 1

    def connect(self, *_args):
        self.connects += 1

    def query(self, _conn, _cursor, statement, *_args):
        self.statements += 1
        if "AS receipts" in statement:
            self.ownership_queries += 1


@asynccontextmanager
async def counted_pool(db):
    counts = PoolCounts()
    engine = db.engine.sync_engine
    original_introspect = asyncpg.connection.Connection._introspect_types

    async def introspect_types(connection, typeoids, timeout):
        counts.type_introspections += 1
        return await original_introspect(connection, typeoids, timeout)

    listeners = {
        "checkout": counts.checkout,
        "checkin": counts.checkin,
        "connect": counts.connect,
        "before_cursor_execute": counts.query,
    }
    for name, callback in listeners.items():
        event.listen(engine, name, callback)
    try:
        with patch.object(asyncpg.connection.Connection, "_introspect_types", introspect_types):
            yield counts
            assert counts.active == 0
    finally:
        for name, callback in listeners.items():
            event.remove(engine, name, callback)


@asynccontextmanager
async def preparation_fixture(monkeypatch, count):
    """Only database resolution is replaced; SQL, auth filters, builders and caches are real."""
    from agentflow_core import wiki_summaries
    from agentflow_core.database import connection
    from agentflow_core.first_party.brand import brand_profile_service, overview
    from agentflow_core.knowledge import kb_lookup, kb_persistence
    from agentflow_core.memory import prompt_memory
    from agentflow_core.prompts import catalog_block
    from agentflow_core.settings import tenant_config_service
    from agentflow_core.wiki import wiki_service

    mentions = sys.modules[prompt_block_registry.get_block("available_mention_types").builder.__module__]

    db = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await db.initialize()
    suffix = uuid4().hex
    agent_id = str(uuid4())
    user_id = canonical_test_user_id(suffix)
    ids = [uuid4() for _ in range(count)]
    partition = f"prompt-test:{suffix}"

    async def database():
        return db

    for module in (
        connection,
        catalog_block,
        kb_lookup,
        kb_persistence,
        overview,
        wiki_summaries,
        prompt_memory,
        wiki_service,
        brand_profile_service,
        tenant_config_service,
        mentions,
    ):
        monkeypatch.setattr(module, "get_database", database)
    set_full_context_fixture(None, os.environ["TENANT"], user_id, agent_id=agent_id)
    # Chat preparation binds the run's resolved policy before any block renders.
    set_memory_policy(MemoryPolicy(), memory_enabled=True)
    set_tools(["load_wiki", "retrieval", "read_kb_document", "load_skill", "load_artifact_spec"])
    registry = PromptBlockRegistry()
    for name in NAMES:
        registry._register(replace(prompt_block_registry.get_block(name)))
    try:
        async with db.async_session_factory() as session:
            session.add(Agent(id=agent_id, name=suffix, is_system_agent=False))
            await session.flush()
            for index, ident in enumerate(ids):
                name = f"prompt_{suffix}_{index:03}"
                session.add_all(
                    [
                        SkillModel(id=ident, name=name, description="Skill fixture", body="Teaching", archived_at=None),
                        ArtifactModel(
                            id=ident,
                            name=name,
                            label="Artifact fixture",
                            description="Fixture",
                            body="Spec",
                        ),
                        KnowledgeBaseModel(
                            id=ident,
                            name=name,
                            description="KB fixture",
                            config=stored_config(),
                            is_public=True,
                            available=True,
                        ),
                    ]
                )
                await session.flush()
                session.add_all(
                    [
                        AgentSkills(agent_id=agent_id, skill_id=ident),
                        AgentArtifacts(agent_id=agent_id, artifact_id=ident),
                        AgentKnowledgeBases(agent_id=agent_id, knowledge_base_id=ident),
                    ]
                )
            session.add_all(
                [
                    Memory(
                        owner_user_id=user_id,
                        scope="user",
                        kind="core",
                        content="Visible personal memory",
                        scope_partition_key=partition,
                    ),
                    Memory(
                        owner_user_id=user_id,
                        scope="agent",
                        agent_id=agent_id,
                        kind="core",
                        content="Visible agent memory",
                        scope_partition_key=partition,
                    ),
                    Memory(
                        owner_user_id=user_id,
                        scope="user",
                        kind="core",
                        content="Hidden sibling memory",
                        scope_partition_key=partition + ":sibling",
                    ),
                    WikiPage(
                        owner_user_id=user_id, path="notes.md", content="Visible wiki", scope_partition_key=partition
                    ),
                    WikiPage(
                        owner_user_id=user_id,
                        path="hidden.md",
                        content="Hidden wiki",
                        scope_partition_key=partition + ":sibling",
                    ),
                ]
            )
            await session.commit()
        # Chat preparation runs under the request's bound tenant; the prompt cache keys on it.
        async with tenant_context(os.environ["TENANT"]):
            with bound_scope_partition(partition):
                yield db, registry, ids
    finally:
        clear_context()
        async with db.async_session_factory() as session:
            for table in ("skills", "artifacts", "knowledge_bases"):
                await session.execute(text(f"DELETE FROM {table} WHERE id=ANY(:ids)"), {"ids": ids})
            for table in ("memories", "wiki_pages"):
                await session.execute(text(f"DELETE FROM {table} WHERE owner_user_id=:user"), {"user": user_id})
            await session.execute(text("DELETE FROM agents WHERE id=:id"), {"id": agent_id})
            await session.commit()
        await db.close()


@pytest.mark.parametrize("count", [1, 50])
async def test_cold_warm_preparation_counts_and_scope_isolation(monkeypatch, count):
    async with preparation_fixture(monkeypatch, count) as (db, registry, ids):
        await db.engine.dispose()  # Truly cold pool, not only a cold prompt cache.
        async with counted_pool(db) as cold:
            result = await registry.build_blocks("MainAgent", names=NAMES, raise_on_error=True)
        # Each catalog composes skill, artifact, and tool roots in one session.
        # Bulk statements and checkouts stay flat from one to fifty resources.
        assert cold.checkouts == 8
        assert cold.statements <= 18
        assert cold.ownership_queries == 4
        # SQLAlchemy's statement counter misses driver metadata round trips.
        # These cold builders must use already-known scalar codecs.
        assert cold.type_introspections == 0
        assert cold.peak <= 4
        assert "Visible personal memory" in result["user_memory"]
        assert "Visible agent memory" in result["user_memory"]
        assert "Hidden sibling memory" not in result["user_memory"]
        assert "notes.md" in result["available_wiki"] and "hidden.md" not in result["available_wiki"]
        assert result["available_skills"].count("<skill>") == count
        assert all(str(ident) in result["available_knowledge_bases"] for ident in ids)
        async with counted_pool(db) as warm:
            assert await registry.build_blocks("MainAgent", names=NAMES, raise_on_error=True) == result
        assert warm.checkouts == warm.statements == 1  # Only live core memories bypass the prompt cache.
        assert warm.ownership_queries == 0
        # Stale cache refreshes use the same database budget as foreground
        # live-memory reads from overlapping chats.
        now = time.monotonic()
        for key, (content, _written, _accessed) in list(registry._cache.items()):
            ttl = registry.get_block(key.block_name).ttl or registry.DEFAULT_TTL_SEC
            registry._cache[key] = (content, now - ttl - 1, now)
        async with counted_pool(db) as stale:
            results = await asyncio.gather(*(registry.build_blocks("MainAgent", names=NAMES) for _ in range(3)))
            await asyncio.gather(*list(registry._refresh_tasks.values()))
        assert results == [result] * 3
        assert stale.checkouts == 10
        assert stale.statements <= 20
        assert stale.ownership_queries == 4
        assert stale.peak <= 4
        # Changing a signed/request allowlist must not reuse the broader cached catalog.
        set_skills([])
        narrowed = await registry.build_blocks("MainAgent", names=NAMES, raise_on_error=True)
        assert "available_skills" not in narrowed


async def test_overlapping_uncached_chats_share_four_checkouts(monkeypatch):
    async with preparation_fixture(monkeypatch, 1) as (db, registry, _ids):
        async with counted_pool(db) as counts:
            results = await asyncio.gather(
                *(registry.build_blocks("MainAgent", names=NAMES, raise_on_error=True) for _ in range(3))
            )
        assert results[0] == results[1] == results[2]
        assert counts.checkouts == 24
        assert counts.peak <= 4


async def test_cancelled_prompt_queries_return_real_pool_slots(requires_database):
    from agentflow_core.utils.prompt_read_budget import prompt_database_read, prompt_database_reads

    db = PostgreSQLSessionPool(parse_database_url(requires_database))
    await db.initialize()
    lock_key = uuid4().int & 0x7FFFFFFF
    params = {"namespace": 1956, "key": lock_key}
    lock_sql = text("SELECT pg_advisory_xact_lock(:namespace, :key)")
    waiting_sql = text(
        "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND classid=:namespace AND objid=:key AND NOT granted"
    )

    async def read():
        with prompt_database_reads():
            async with prompt_database_read(db), db.async_session_factory() as session:
                await session.execute(lock_sql, params)

    try:
        async with db.engine.connect() as blocker:
            await blocker.execute(lock_sql, params)
            tasks = [asyncio.create_task(read()) for _ in range(12)]
            try:
                async with asyncio.timeout(5):
                    while (await blocker.execute(waiting_sql, params)).scalar_one() != 4:
                        pass
                for task in tasks:
                    task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                assert (await blocker.execute(waiting_sql, params)).scalar_one() == 0
                assert db.engine.sync_engine.pool.checkedout() == 1  # Only the test blocker remains.
            finally:
                for task in tasks:
                    if not task.done():
                        task.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)
                await blocker.rollback()
        await asyncio.wait_for(asyncio.gather(*(read() for _ in range(12))), 5)
        assert db.engine.sync_engine.pool.checkedout() == 0
    finally:
        await db.close()
