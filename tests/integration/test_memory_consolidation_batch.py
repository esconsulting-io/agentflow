"""Real-Postgres contracts for batched sleep-time memory persistence."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import SQLAlchemyError

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.database.base import MemoryData, MemoryMutationData
from agentflow_core.database.connection import parse_database_url
from agentflow_core.database.postgresql import PostgreSQLSessionPool
from agentflow_core.memory import memory_service, prompt_memory, sleep_time
from agentflow_core.memory.memory_service import MAX_MEMORY_OPERATIONS, MemoryOperation
from agentflow_core.memory.prompt_memory import MemoryScopePartition
from agentflow_core.memory.store import MemoryStore
from agentflow_core.utils.datetime_utils import utc_now_aware
from tests.fixtures.settings import user_settings_fixture
from tests.utils.real_data_factory import RealTestDataFactory

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
]


@dataclass(frozen=True)
class MemoryTestCase:
    database: PostgreSQLSessionPool
    user_id: str


def _vector(position: int) -> list[float]:
    vector = [0.0] * 1536
    vector[position] = 1.0
    return vector


def _full_core_contents() -> list[str]:
    """Six core rows of about 785 budget tokens each: the user scope sits just under its token budget."""
    return [f"Fact {index}:" + " note" * 780 for index in range(6)]


@pytest.fixture
async def memory_case() -> AsyncIterator[MemoryTestCase]:
    database = PostgreSQLSessionPool(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    user_id = f"memory-batch-{uuid4().hex}"
    try:
        yield MemoryTestCase(database=database, user_id=user_id)
    finally:
        async with database.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM memories WHERE owner_user_id = :owner_user_id"), {"owner_user_id": user_id}
            )
            await session.commit()
        await database.close()


@contextmanager
def _capture_statements(database: PostgreSQLSessionPool) -> Iterator[list[str]]:
    assert database.engine is not None
    statements: list[str] = []

    def capture(_conn, _cursor, statement, _parameters, _context, _executemany) -> None:
        statements.append(statement)

    event.listen(database.engine.sync_engine, "before_cursor_execute", capture)
    try:
        yield statements
    finally:
        event.remove(database.engine.sync_engine, "before_cursor_execute", capture)


async def _seed(
    database: PostgreSQLSessionPool,
    user_id: str,
    operations: list[MemoryMutationData],
) -> list[MemoryData]:
    return (await MemoryStore(database).apply_memory_operations(user_id, operations)).rows


@pytest.mark.parametrize("action", ["update", "delete"])
@pytest.mark.parametrize("racing_correction", [False, True])
async def test_memory_review_cannot_replace_or_delete_a_newer_user_correction(
    memory_case: MemoryTestCase, monkeypatch: pytest.MonkeyPatch, action: str, racing_correction: bool
) -> None:
    """The reviewed version reaches PostgreSQL; a later user edit rejects every operation in the stale batch."""
    database, user_id = memory_case.database, memory_case.user_id
    [reviewed] = await _seed(
        database, user_id, [MemoryMutationData(action="add", kind="core", content="Friday meeting")]
    )

    async def review(**_kwargs):
        if racing_correction:
            await MemoryStore(database).update_memory(
                user_id, reviewed.id, content="Monday meeting", expected_updated_at=reviewed.updated_at
            )
        operations = [
            {
                "action": "add",
                "memory_number": None,
                "scope": "user",
                "agent_id": None,
                "kind": "core",
                "content": "Other fact from the review",
                "valid_until": None,
                "set_valid_until": False,
            },
            {
                "action": action,
                "memory_number": 1,
                "scope": "user",
                "agent_id": None,
                "kind": None,
                "content": "Saturday meeting" if action == "update" else None,
                "valid_until": None,
                "set_valid_until": False,
            },
        ]
        return SimpleNamespace(
            choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps({"operations": operations})))]
        )

    monkeypatch.setattr(prompt_memory, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(memory_service, "invalidate_user_prompt_block_cache", lambda **_: None)
    monkeypatch.setattr(
        sleep_time.SettingsReader,
        "get_settings",
        AsyncMock(return_value=user_settings_fixture({"capabilities": {"memoryLearningEnabled": True}})),
    )
    monkeypatch.setattr(
        sleep_time,
        "resolve_task_model",
        AsyncMock(return_value=SimpleNamespace(model="openai/gpt-5.4-mini", policy=SimpleNamespace(mode="platform"))),
    )
    monkeypatch.setattr(
        "agentflow_core.utils.service_registry.ServiceRegistry.get",
        lambda _name: SimpleNamespace(create_chat_completion=review),
    )
    outcomes = []
    await sleep_time._run_sleep_time_creation(
        conversation_id=RealTestDataFactory.create_unique_id("memory-review"),
        user_id=user_id,
        outcome=lambda name, **_: outcomes.append(name),
        prompt="Review the settled conversation",
        current_memories=[reviewed],
        active_agent_id=None,
        on_provider_dispatch=lambda: None,
        partition=MemoryScopePartition(None),
    )
    persisted = await MemoryStore(database).list_memories(user_id)
    if racing_correction:
        assert outcomes == ["skipped_invariant"]
        assert [(row.id, row.content) for row in persisted] == [(reviewed.id, "Monday meeting")]
    else:
        assert outcomes == ["updated"]
        assert {row.content for row in persisted} == (
            {"Other fact from the review", "Saturday meeting"} if action == "update" else {"Other fact from the review"}
        )


async def test_tenant_embedding_write_batch_and_recall_preserve_model_and_partition(
    memory_case: MemoryTestCase, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Native Titan vectors persist and search without mixing OpenAI or sibling rows."""
    from agentflow_core.memory import embedding
    from agentflow_core.memory.prompt_memory import MemoryScopePartition

    database, user_id = memory_case.database, memory_case.user_id
    titan = "bedrock/amazon.titan-embed-text-v2:0"
    model_policy = AsyncMock(return_value=SimpleNamespace(model=titan, policy=SimpleNamespace(mode="platform")))
    monkeypatch.setattr(embedding, "resolve_tenant_model", model_policy)
    monkeypatch.setattr(prompt_memory, "get_database", AsyncMock(return_value=database))

    async def documents(_self, contents):
        return [[1.0, 0.0] + [0.0] * 1022 for _ in contents]

    monkeypatch.setattr(embedding.LiteLLMEmbedder, "embed_documents", documents)
    monkeypatch.setattr(embedding.LiteLLMEmbedder, "embed_query", AsyncMock(return_value=[1.0] + [0.0] * 1023))
    partition = MemoryScopePartition("external:account:athens")
    result = await memory_service.create_memory(user_id, "initial fact", "archival", partition=partition)
    assert result.outcome == "created"
    created = result.memory
    await memory_service.apply_memory_operations(
        user_id,
        [
            MemoryOperation(
                action="update",
                id=created.id,
                expected_updated_at=created.updated_at,
                scope="user",
                content="updated fact",
            )
        ],
        partition=partition,
    )
    await MemoryStore(database).create_memory(
        user_id,
        "user",
        None,
        "archival",
        "other embedding space",
        content_embedding=_vector(0),
        content_embedding_model=DEFAULT_EMBEDDING_MODEL,
        scope_partition_key=partition.scope_partition_key,
    )
    await MemoryStore(database).create_memory(
        user_id,
        "user",
        None,
        "archival",
        "sibling secret",
        content_embedding=_vector(0),
        content_embedding_model=titan,
        scope_partition_key="external:account:sparta",
    )

    recall = await memory_service.recall_archival_matches(
        user_id, "semanticneedle", min_score=0.9, limit=10, partition=partition
    )
    assert recall.search == "hybrid"
    assert [match.id for match in recall.matches] == [created.id]
    assert model_policy.await_count == 3  # One policy read per write, batch, or recall, never per row.
    async with database.async_session_factory() as session:
        persisted = (
            await session.execute(
                text(
                    "SELECT content, vector_dims(content_embedding), content_embedding_model "
                    "FROM memories WHERE id = CAST(:id AS uuid)"
                ),
                {"id": created.id},
            )
        ).one()
    assert tuple(persisted) == ("updated fact", 1536, titan)


async def _insert_unlabelled_archival(
    database: PostgreSQLSessionPool,
    user_id: str,
    content: str,
    vector: list[float],
) -> str:
    async with database.async_session_factory() as session:
        memory_id = (
            await session.execute(
                text(
                    """
                    INSERT INTO memories (
                        owner_user_id, scope, kind, content, content_embedding,
                        content_embedding_model, created_at, updated_at
                    ) VALUES (
                        :owner_user_id, 'user', 'archival', :content,
                        CAST(CAST(:embedding AS real[]) AS vector), NULL, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    )
                    RETURNING id::text
                    """
                ),
                {"owner_user_id": user_id, "content": content, "embedding": vector},
            )
        ).scalar_one()
        await session.commit()
    return str(memory_id)


async def _insert_archival_with_model(
    database: PostgreSQLSessionPool,
    user_id: str,
    content: str,
    vector: list[float],
    embedding_model: str,
) -> str:
    async with database.async_session_factory() as session:
        memory_id = (
            await session.execute(
                text(
                    """
                    INSERT INTO memories (
                        owner_user_id, scope, kind, content, content_embedding,
                        content_embedding_model, created_at, updated_at
                    ) VALUES (
                        :owner_user_id, 'user', 'archival', :content,
                        CAST(CAST(:embedding AS real[]) AS vector), :embedding_model,
                        CURRENT_TIMESTAMP, CURRENT_TIMESTAMP
                    )
                    RETURNING id::text
                    """
                ),
                {
                    "owner_user_id": user_id,
                    "content": content,
                    "embedding": vector,
                    "embedding_model": embedding_model,
                },
            )
        ).scalar_one()
        await session.commit()
    return str(memory_id)


async def test_expired_archival_stays_listed_and_counted(
    memory_case: MemoryTestCase,
) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    await _seed(
        database,
        user_id,
        [
            MemoryMutationData(
                action="add",
                kind="archival",
                content="This archival fact expired before the live test started.",
                content_embedding=_vector(0),
                content_embedding_model=DEFAULT_EMBEDDING_MODEL,
                valid_until=utc_now_aware() - timedelta(minutes=1),
            )
        ],
    )

    [expired] = await MemoryStore(database).list_memories(user_id, kind="archival")
    assert expired.valid_until is not None and expired.valid_until < utc_now_aware()
    assert await MemoryStore(database).count_memories(user_id, kind="archival") == 1


async def test_memory_mutations_return_committed_embedding_provenance(
    memory_case: MemoryTestCase,
) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    created = (
        await MemoryStore(database).create_memory(
            user_id,
            "user",
            None,
            "archival",
            "created with provenance",
            content_embedding=_vector(0),
            content_embedding_model=DEFAULT_EMBEDDING_MODEL,
        )
    ).memory
    assert created.content_embedding_model == DEFAULT_EMBEDDING_MODEL

    updated = await MemoryStore(database).update_memory(
        user_id,
        created.id,
        kind="core",
    )
    assert updated is not None
    assert updated.content_embedding_model is None

    [batched] = (
        await MemoryStore(database).apply_memory_operations(
            user_id,
            [
                MemoryMutationData(
                    action="add",
                    kind="archival",
                    content="batched with provenance",
                    content_embedding=_vector(1),
                    content_embedding_model=DEFAULT_EMBEDDING_MODEL,
                )
            ],
        )
    ).rows
    assert batched.content_embedding_model == DEFAULT_EMBEDDING_MODEL


async def test_memory_lookup_requires_owner_agent_and_runtime_partition(memory_case: MemoryTestCase) -> None:
    """Memory reads and mutations are bound to owner, agent scope, and runtime partition."""
    database, user_id = memory_case.database, memory_case.user_id
    foreign_user = f"{user_id}-foreign"
    partition_a = "external:account:athens"
    partition_b = "external:account:sparta"
    agent_a = "agent-alpha"
    agent_b = "agent-beta"

    owner_row = (
        await MemoryStore(database).create_memory(
            user_id,
            "agent",
            agent_a,
            "core",
            "owner / agent-alpha / athens",
            scope_partition_key=partition_a,
        )
    ).memory
    wrong_partition = (
        await MemoryStore(database).create_memory(
            user_id,
            "agent",
            agent_a,
            "core",
            "owner / agent-alpha / sparta",
            scope_partition_key=partition_b,
        )
    ).memory
    await MemoryStore(database).create_memory(
        user_id,
        "agent",
        agent_b,
        "core",
        "owner / agent-beta / athens",
        scope_partition_key=partition_a,
    )
    await MemoryStore(database).create_memory(
        foreign_user,
        "agent",
        agent_a,
        "core",
        "foreign owner / agent-alpha / athens",
        scope_partition_key=partition_a,
    )

    try:
        visible = await MemoryStore(database).list_memories(
            user_id,
            scope="agent",
            agent_id=agent_a,
            scope_partition_key=partition_a,
        )
        assert [row.id for row in visible] == [owner_row.id]
        assert (
            await MemoryStore(database).get_memory(
                user_id,
                wrong_partition.id,
                scope_partition_key=partition_a,
            )
            is None
        )
        assert (
            await MemoryStore(database).get_memory(
                foreign_user,
                owner_row.id,
                scope_partition_key=partition_a,
            )
            is None
        )
        assert await MemoryStore(database).get_memory(user_id, owner_row.id, scope_partition_key=None) is None
        assert (
            await MemoryStore(database).update_memory(
                user_id,
                owner_row.id,
                content="wrong-partition update",
                scope_partition_key=partition_b,
            )
            is None
        )
        assert (
            await MemoryStore(database).delete_memory(
                user_id,
                owner_row.id,
                scope_partition_key=partition_b,
            )
            is None
        )
        assert (
            await MemoryStore(database).delete_memory(
                user_id,
                owner_row.id,
                requesting_agent_id=agent_b,
                enforce_agent_scope=True,
                scope_partition_key=partition_a,
            )
            is None
        )
        preserved = await MemoryStore(database).get_memory(user_id, owner_row.id, scope_partition_key=partition_a)
        assert preserved is not None
        assert preserved.content == "owner / agent-alpha / athens"
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM memories WHERE owner_user_id = :user"), {"user": foreign_user})
            await session.commit()


async def test_mixed_batch_preserves_behavior_and_uses_constant_persistence_queries(
    memory_case: MemoryTestCase,
) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    matching_vector = _vector(0)
    seeded = await _seed(
        database,
        user_id,
        [
            MemoryMutationData(action="add", kind="core", content="update me"),
            MemoryMutationData(
                action="add",
                kind="archival",
                content="clear my vector",
                content_embedding=_vector(1),
                content_embedding_model=DEFAULT_EMBEDDING_MODEL,
            ),
            MemoryMutationData(action="add", kind="core", content="delete me"),
            MemoryMutationData(
                action="add",
                kind="archival",
                content="existing duplicate",
                content_embedding=matching_vector,
                content_embedding_model=DEFAULT_EMBEDDING_MODEL,
            ),
        ],
    )
    update_id, clear_id, delete_id, redirect_id = (row.id for row in seeded)
    operations = [
        MemoryOperation(action="add", kind="core", content="new core"),
        MemoryOperation(
            action="update", id=update_id, expected_updated_at=seeded[0].updated_at, content="updated core"
        ),
        MemoryOperation(action="update", id=clear_id, expected_updated_at=seeded[1].updated_at, kind="core"),
        MemoryOperation(action="delete", id=delete_id, expected_updated_at=seeded[2].updated_at),
        MemoryOperation(action="add", kind="archival", content="existing duplicate"),
        MemoryOperation(action="add", kind="archival", content="separate fact with the same embedding"),
    ]

    with (
        _capture_statements(database) as statements,
        patch.object(prompt_memory, "get_database", new=AsyncMock(return_value=database)),
        patch.object(
            memory_service,
            "embed_memory_contents",
            new=AsyncMock(return_value=[matching_vector, matching_vector]),
        ),
        patch.object(memory_service, "invalidate_user_prompt_block_cache"),
    ):
        results = await memory_service.apply_memory_operations(user_id, operations)

    assert [row.content for row in results] == [
        "new core",
        "updated core",
        "clear my vector",
        "existing duplicate",
        "separate fact with the same embedding",
    ]
    assert results[3].id == redirect_id
    assert results[4].id != redirect_id

    # One target preload, one exact-duplicate lookup, one transactional target
    # lock, and one embedding UPDATE for the whole payload; no vector probe.
    assert sum("memory_target_preload" in statement for statement in statements) == 1
    assert sum("memory_duplicate_preload" in statement for statement in statements) == 1
    assert not any("hnsw.ef_search" in statement for statement in statements)
    assert sum("memory_target_lock" in statement for statement in statements) == 1
    assert sum("memory_embedding_batch" in statement for statement in statements) == 1
    assert not any(
        "UPDATE memories SET" in statement
        and "content_embedding_model" in statement
        and "memory_embedding_batch" not in statement
        for statement in statements
    )

    rows = await MemoryStore(database).list_memories(user_id)
    by_id = {row.id: row for row in rows}
    assert delete_id not in by_id
    assert by_id[update_id].content == "updated core"
    assert by_id[clear_id].kind == "core"
    assert by_id[redirect_id].content == "existing duplicate"
    assert {row.content for row in rows} >= {"new core", "separate fact with the same embedding"}

    async with database.async_session_factory() as session:
        embedding_rows = (
            await session.execute(
                text(
                    """
                    SELECT
                        id::text,
                        content_embedding IS NULL AS embedding_is_null,
                        content_embedding_model
                    FROM memories
                    WHERE owner_user_id = :owner_user_id
                    """
                ),
                {"owner_user_id": user_id},
            )
        ).all()
    embedding_state = {row[0]: (row[1], row[2]) for row in embedding_rows}
    assert embedding_state[clear_id] == (True, None)
    assert embedding_state[redirect_id] == (False, DEFAULT_EMBEDDING_MODEL)
    assert embedding_state[results[4].id] == (False, DEFAULT_EMBEDDING_MODEL)


async def test_concurrent_archival_creates_coalesce_in_one_row(
    memory_case: MemoryTestCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, user_id = memory_case.database, memory_case.user_id

    async def embed(contents: list[str], *, model: str) -> list[list[float]]:
        return [_vector(0) for _ in contents]

    monkeypatch.setattr(prompt_memory, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(memory_service, "embed_memory_contents", embed)
    monkeypatch.setattr(memory_service, "invalidate_user_prompt_block_cache", lambda **_: None)

    results = await asyncio.gather(
        memory_service.create_memory(user_id, "Acme renewal closes September 30.", "archival"),
        memory_service.create_memory(user_id, "Acme renewal closes September 30.", "archival"),
    )

    rows = await MemoryStore(database).list_memories(user_id, kind="archival")
    assert len(rows) == 1
    assert results[0].memory.id == results[1].memory.id == rows[0].id
    assert sorted(result.outcome for result in results) == ["created", "unchanged_duplicate"]
    assert rows[0].content == "Acme renewal closes September 30."


@pytest.mark.parametrize("mutation", ["update", "batch_update", "delete"])
async def test_archival_mutation_waits_for_exact_duplicate_lookup(
    memory_case: MemoryTestCase,
    monkeypatch: pytest.MonkeyPatch,
    mutation: str,
) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    vector = _vector(0)
    existing = (
        await MemoryStore(database).create_memory(
            user_id,
            "user",
            None,
            "archival",
            "original fact",
            content_embedding=vector,
            content_embedding_model=DEFAULT_EMBEDDING_MODEL,
        )
    ).memory

    probe_reached = asyncio.Event()
    release_probe = asyncio.Event()
    store = MemoryStore(database)
    original_probe = store._find_memory_duplicates

    async def paused_probe(session, owner_user_id, candidates, **kwargs):
        result = await original_probe(session, owner_user_id, candidates, **kwargs)
        probe_reached.set()
        await release_probe.wait()
        return result

    monkeypatch.setattr(store, "_find_memory_duplicates", paused_probe)
    dedup_add = asyncio.create_task(
        store.create_memory(
            user_id,
            "user",
            None,
            "archival",
            "original fact",
            content_embedding=vector,
            content_embedding_model=DEFAULT_EMBEDDING_MODEL,
        )
    )
    await asyncio.wait_for(probe_reached.wait(), timeout=5)

    async def run_mutation():
        if mutation == "update":
            return await MemoryStore(database).update_memory(
                user_id,
                existing.id,
                content="explicit update",
                content_embedding=vector,
                content_embedding_model=DEFAULT_EMBEDDING_MODEL,
            )
        if mutation == "batch_update":
            [result] = (
                await MemoryStore(database).apply_memory_operations(
                    user_id,
                    [
                        MemoryMutationData(
                            action="update",
                            id=existing.id,
                            expected_updated_at=existing.updated_at,
                            scope="user",
                            content="explicit update",
                            content_embedding=vector,
                            content_embedding_model=DEFAULT_EMBEDDING_MODEL,
                        )
                    ],
                )
            ).rows
            return result
        return await MemoryStore(database).delete_memory(user_id, existing.id)

    mutation_task = asyncio.create_task(run_mutation())
    await asyncio.sleep(0)

    release_probe.set()
    mutation_result = await asyncio.wait_for(mutation_task, timeout=5)
    assert (await asyncio.wait_for(dedup_add, timeout=5)).memory.id == existing.id

    active = await MemoryStore(database).list_memories(user_id)
    if mutation == "delete":
        assert mutation_result is not None
        assert mutation_result.id == existing.id
        assert active == []
    else:
        assert mutation_result is not None
        assert mutation_result.id == existing.id
        assert [row.content for row in active] == ["explicit update"]


async def test_concurrent_archival_batches_coalesce_in_one_row(
    memory_case: MemoryTestCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, user_id = memory_case.database, memory_case.user_id

    async def embed(contents: list[str], *, model: str) -> list[list[float]]:
        return [_vector(0) for _ in contents]

    monkeypatch.setattr(prompt_memory, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(memory_service, "embed_memory_contents", embed)
    monkeypatch.setattr(memory_service, "invalidate_user_prompt_block_cache", lambda **_: None)

    async def add(content: str) -> list[MemoryData]:
        return await memory_service.apply_memory_operations(
            user_id,
            [MemoryOperation(action="add", kind="archival", content=content)],
        )

    results = await asyncio.gather(
        add("Acme renewal closes September 30."),
        add("Acme renewal closes September 30."),
    )

    rows = await MemoryStore(database).list_memories(user_id, kind="archival")
    assert len(rows) == 1
    assert results[0][0].id == results[1][0].id == rows[0].id


async def test_archival_add_does_not_revive_an_expired_row(
    memory_case: MemoryTestCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    [existing] = await _seed(
        database,
        user_id,
        [
            MemoryMutationData(
                action="add",
                kind="archival",
                content="Acme renewal closes September 30.",
                content_embedding=_vector(0),
                content_embedding_model=DEFAULT_EMBEDDING_MODEL,
                valid_until=datetime(2020, 1, 1, tzinfo=timezone.utc),
            )
        ],
    )

    async def embed(contents: list[str], *, model: str) -> list[list[float]]:
        return [_vector(0) for _ in contents]

    monkeypatch.setattr(prompt_memory, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(memory_service, "embed_memory_contents", embed)
    monkeypatch.setattr(memory_service, "invalidate_user_prompt_block_cache", lambda **_: None)

    [result] = await memory_service.apply_memory_operations(
        user_id,
        [
            MemoryOperation(
                action="add",
                kind="archival",
                content="Acme renewal closes September 30.",
                valid_until=datetime(2020, 1, 1, tzinfo=timezone.utc),
            )
        ],
    )

    assert result.id != existing.id
    expired = await MemoryStore(database).get_memory(user_id, existing.id)
    assert expired is not None
    assert expired.valid_until == datetime(2020, 1, 1, tzinfo=timezone.utc)


async def test_core_budget_rejects_service_create_without_partial_write(memory_case: MemoryTestCase) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    content = "New fact:" + " word" * 700
    await _seed(
        database,
        user_id,
        [MemoryMutationData(action="add", kind="core", content=value) for value in _full_core_contents()],
    )

    with (
        patch.object(prompt_memory, "get_database", new=AsyncMock(return_value=database)),
        pytest.raises(ValueError, match="user core memory budget"),
    ):
        await memory_service.create_memory(user_id, content, "core")

    rows = await MemoryStore(database).list_memories(user_id, scope="user", kind="core")
    assert len(rows) == 6


async def test_core_budget_rejects_a_batch_without_partial_write(memory_case: MemoryTestCase) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    content = "New fact:" + " word" * 700
    await _seed(
        database,
        user_id,
        [MemoryMutationData(action="add", kind="core", content=value) for value in _full_core_contents()],
    )

    with pytest.raises(ValueError, match="user core memory budget"):
        await MemoryStore(database).apply_memory_operations(
            user_id,
            [MemoryMutationData(action="add", kind="core", content=content)],
        )

    rows = await MemoryStore(database).list_memories(user_id, scope="user", kind="core")
    assert len(rows) == 6


async def test_core_budget_rejects_an_update_without_partial_write(memory_case: MemoryTestCase) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    content = "New fact:" + " word" * 700
    seeded = await _seed(
        database,
        user_id,
        [MemoryMutationData(action="add", kind="core", content=value) for value in _full_core_contents()]
        + [MemoryMutationData(action="add", kind="core", content="x")],
    )
    target = next(row for row in seeded if row.content == "x")

    with pytest.raises(ValueError, match="user core memory budget"):
        await MemoryStore(database).update_memory(user_id, target.id, content=content)

    unchanged = await MemoryStore(database).get_memory(user_id, target.id)
    assert unchanged is not None
    assert unchanged.content == "x"


async def test_batch_core_update_retires_exact_duplicate(memory_case: MemoryTestCase) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    seeded = await _seed(
        database,
        user_id,
        [
            MemoryMutationData(action="add", kind="core", content="old preference"),
            MemoryMutationData(action="add", kind="core", content="new preference"),
        ],
    )
    target, duplicate = seeded

    results = (
        await MemoryStore(database).apply_memory_operations(
            user_id,
            [
                MemoryMutationData(
                    action="update",
                    id=target.id,
                    expected_updated_at=target.updated_at,
                    kind="core",
                    content=duplicate.content,
                )
            ],
        )
    ).rows

    assert [row.id for row in results] == [target.id]
    assert await MemoryStore(database).get_memory(user_id, duplicate.id) is None
    rows = await MemoryStore(database).list_memories(user_id, scope="user", kind="core")
    assert [(row.id, row.content) for row in rows] == [(target.id, "new preference")]


async def test_batch_rejects_converging_core_updates_without_partial_write(memory_case: MemoryTestCase) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    seeded = await _seed(
        database,
        user_id,
        [
            MemoryMutationData(action="add", kind="core", content="first preference"),
            MemoryMutationData(action="add", kind="core", content="second preference"),
        ],
    )
    first, second = seeded

    with pytest.raises(ValueError, match="multiple core updates"):
        await MemoryStore(database).apply_memory_operations(
            user_id,
            [
                MemoryMutationData(
                    action="update",
                    id=first.id,
                    expected_updated_at=first.updated_at,
                    kind="core",
                    content="same preference",
                ),
                MemoryMutationData(
                    action="update",
                    id=second.id,
                    expected_updated_at=second.updated_at,
                    kind="core",
                    content="same preference",
                ),
            ],
        )

    rows = await MemoryStore(database).list_memories(user_id, scope="user", kind="core")
    assert {row.content for row in rows} == {"first preference", "second preference"}


async def test_exact_core_add_refreshes_existing_row_without_cross_scope_dedup(
    requires_database: str,
    memory_case: MemoryTestCase,
) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    content = "User prefers concise replies."

    first = (await memory_service.create_memory(user_id, content, "core", source_conversation_id="conv-1")).memory
    second = (await memory_service.create_memory(user_id, content, "core", source_conversation_id="conv-2")).memory

    assert second.id == first.id
    assert second.updated_at >= first.updated_at
    assert second.source_conversation_id == "conv-2"

    [batch_result] = (
        await MemoryStore(database).apply_memory_operations(
            user_id,
            [
                MemoryMutationData(
                    action="add",
                    kind="core",
                    content=content,
                    source_conversation_id="conv-3",
                )
            ],
        )
    ).rows
    assert batch_result.id == first.id
    assert batch_result.source_conversation_id == "conv-3"
    assert await MemoryStore(database).count_memories(user_id, scope="user", kind="core") == 1

    agent_result = (
        await memory_service.create_memory(
            user_id,
            content,
            "core",
            scope="agent",
            agent_id="agent-x",
        )
    ).memory
    assert agent_result.id != first.id


async def test_identical_core_adds_in_one_batch_share_a_row(memory_case: MemoryTestCase) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    content = "User prefers concise replies."

    results = (
        await MemoryStore(database).apply_memory_operations(
            user_id,
            [
                MemoryMutationData(action="add", kind="core", content=content, source_conversation_id="conv-1"),
                MemoryMutationData(action="add", kind="core", content=content, source_conversation_id="conv-2"),
            ],
        )
    ).rows

    assert len(results) == 2
    assert results[0].id == results[1].id
    assert results[1].source_conversation_id == "conv-2"
    assert await MemoryStore(database).count_memories(user_id, scope="user", kind="core") == 1


async def test_explicit_core_correction_updates_the_canonical_row(memory_case: MemoryTestCase) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    [existing] = await _seed(
        database,
        user_id,
        [MemoryMutationData(action="add", kind="core", content="I live in Boston.")],
    )

    [updated] = (
        await MemoryStore(database).apply_memory_operations(
            user_id,
            [
                MemoryMutationData(
                    action="update",
                    id=existing.id,
                    expected_updated_at=existing.updated_at,
                    scope="user",
                    kind="core",
                    content="I live in New York.",
                    source_conversation_id="conversation-correction",
                )
            ],
        )
    ).rows

    assert updated.id == existing.id
    assert updated.content == "I live in New York."
    assert updated.source_conversation_id == "conversation-correction"
    assert await MemoryStore(database).count_memories(user_id, scope="user", kind="core") == 1


async def test_duplicate_targets_fail_before_any_database_query(memory_case: MemoryTestCase) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    [existing] = await _seed(
        database,
        user_id,
        [MemoryMutationData(action="add", kind="core", content="preserve me")],
    )

    with (
        _capture_statements(database) as statements,
        patch.object(prompt_memory, "get_database", new=AsyncMock(return_value=database)),
        pytest.raises(ValueError, match="duplicate memory operation"),
    ):
        await memory_service.apply_memory_operations(
            user_id,
            [
                MemoryOperation(
                    action="update", id=existing.id, expected_updated_at=existing.updated_at, content="changed"
                ),
                MemoryOperation(action="delete", id=existing.id, expected_updated_at=existing.updated_at),
            ],
        )

    assert statements == []
    persisted = await MemoryStore(database).get_memory(user_id, existing.id)
    assert persisted is not None
    assert persisted.content == "preserve me"


async def test_safe_operation_cap_rejects_before_database_access(memory_case: MemoryTestCase) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    operations = [
        MemoryOperation(action="add", kind="core", content=f"fact {index}")
        for index in range(MAX_MEMORY_OPERATIONS + 1)
    ]

    with (
        _capture_statements(database) as statements,
        patch.object(prompt_memory, "get_database", new=AsyncMock(return_value=database)),
        pytest.raises(ValueError, match="memory operations cannot exceed 20 items"),
    ):
        await memory_service.apply_memory_operations(user_id, operations)

    assert statements == []
    assert await MemoryStore(database).count_memories(user_id) == 0


async def test_embedding_payload_failure_rolls_back_every_mutation(memory_case: MemoryTestCase) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    seeded = await _seed(
        database,
        user_id,
        [
            MemoryMutationData(action="add", kind="core", content="original update"),
            MemoryMutationData(action="add", kind="core", content="original delete"),
        ],
    )

    with pytest.raises(SQLAlchemyError):
        await MemoryStore(database).apply_memory_operations(
            user_id,
            [
                MemoryMutationData(
                    action="update", id=seeded[0].id, expected_updated_at=seeded[0].updated_at, content="must roll back"
                ),
                MemoryMutationData(action="delete", id=seeded[1].id, expected_updated_at=seeded[1].updated_at),
                # A one-dimensional vector cannot be assigned to vector(1536).
                MemoryMutationData(
                    action="add",
                    kind="archival",
                    content="must not insert",
                    content_embedding=[1.0],
                    content_embedding_model=DEFAULT_EMBEDDING_MODEL,
                ),
            ],
        )

    rows = await MemoryStore(database).list_memories(user_id)
    assert {row.id: row.content for row in rows} == {
        seeded[0].id: "original update",
        seeded[1].id: "original delete",
    }


async def test_archival_recall_persists_user_and_agent_scope_isolation(memory_case: MemoryTestCase) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    other_user_id = f"memory-batch-{uuid4().hex}"
    agent_a = f"agent-{uuid4().hex}"
    agent_b = f"agent-{uuid4().hex}"
    vector = _vector(0)
    await _seed(
        database,
        user_id,
        [
            MemoryMutationData(
                action="add",
                kind="archival",
                content="user fact",
                content_embedding=vector,
                content_embedding_model=DEFAULT_EMBEDDING_MODEL,
            ),
            MemoryMutationData(
                action="add",
                kind="archival",
                scope="agent",
                agent_id=agent_a,
                content="agent A fact",
                content_embedding=vector,
                content_embedding_model=DEFAULT_EMBEDDING_MODEL,
            ),
        ],
    )

    visible_to_a = await MemoryStore(database).recall_archival_memories(
        user_id,
        "",
        agent_id=agent_a,
        limit=10,
        min_score=0.0,
        query_embedding=None,
        query_embedding_model=None,
    )
    visible_to_b = await MemoryStore(database).recall_archival_memories(
        user_id,
        "",
        agent_id=agent_b,
        limit=10,
        min_score=0.0,
        query_embedding=None,
        query_embedding_model=None,
    )
    visible_to_other_user = await MemoryStore(database).recall_archival_memories(
        other_user_id,
        "",
        agent_id=agent_a,
        limit=10,
        min_score=0.0,
        query_embedding=None,
        query_embedding_model=None,
    )

    assert [(match.scope, match.agent_id, match.content) for match in visible_to_a.matches] == [
        ("user", None, "user fact"),
        ("agent", agent_a, "agent A fact"),
    ]
    assert [(match.scope, match.agent_id, match.content) for match in visible_to_b.matches] == [
        ("user", None, "user fact")
    ]
    assert visible_to_other_user.matches == []


async def test_archival_vector_recall_applies_semantic_floor_in_real_postgres(memory_case: MemoryTestCase) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    await _seed(
        database,
        user_id,
        [
            MemoryMutationData(
                action="add",
                kind="archival",
                content="matching vector",
                content_embedding=_vector(0),
                content_embedding_model=DEFAULT_EMBEDDING_MODEL,
            ),
            MemoryMutationData(
                action="add",
                kind="archival",
                content="orthogonal vector",
                content_embedding=_vector(1),
                content_embedding_model=DEFAULT_EMBEDDING_MODEL,
            ),
        ],
    )

    matches = await MemoryStore(database).recall_archival_memories(
        user_id,
        "no lexical overlap",
        limit=10,
        min_score=0.99,
        query_embedding=_vector(0),
        query_embedding_model=DEFAULT_EMBEDDING_MODEL,
    )

    assert [match.content for match in matches.matches] == ["matching vector"]


async def test_same_width_different_model_isolated_from_semantic_candidates_and_exact_reuse(
    memory_case: MemoryTestCase,
) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    vector = _vector(0)
    [current] = await _seed(
        database,
        user_id,
        [
            MemoryMutationData(
                action="add",
                kind="archival",
                content="current model fact",
                content_embedding=vector,
                content_embedding_model=DEFAULT_EMBEDDING_MODEL,
            ),
        ],
    )
    foreign_id = await _insert_archival_with_model(
        database,
        user_id,
        "foreign model fact",
        vector,
        "cohere/embed-english-v3.0",
    )
    unlabelled_id = await _insert_unlabelled_archival(database, user_id, "unlabelled model fact", vector)

    matches = await MemoryStore(database).recall_archival_memories(
        user_id,
        "no lexical overlap",
        limit=10,
        min_score=0.99,
        query_embedding=vector,
        query_embedding_model=DEFAULT_EMBEDDING_MODEL,
    )
    candidates = await MemoryStore(database).select_archival_candidates(
        user_id,
        scope="user",
        agent_id=None,
        query_embedding=vector,
        query_embedding_model=DEFAULT_EMBEDDING_MODEL,
        limit=10,
    )
    assert [match.id for match in matches.matches] == [current.id]
    assert [candidate.id for candidate in candidates] == [current.id]
    same_text_other_model = await MemoryStore(database).create_memory(
        user_id,
        "user",
        None,
        "archival",
        "foreign model fact",
        content_embedding=vector,
        content_embedding_model=DEFAULT_EMBEDDING_MODEL,
    )
    assert same_text_other_model.outcome == "created"
    assert same_text_other_model.memory.id not in {foreign_id, unlabelled_id}
    all_ids = {current.id, foreign_id, unlabelled_id, same_text_other_model.memory.id}
    assert {row.id for row in await MemoryStore(database).list_memories(user_id)} == all_ids


async def test_keyword_recall_retains_rows_from_a_different_embedding_model(memory_case: MemoryTestCase) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    foreign_id = await _insert_archival_with_model(
        database,
        user_id,
        "quasarledger renewal detail",
        _vector(0),
        "cohere/embed-english-v3.0",
    )
    unlabelled_id = await _insert_unlabelled_archival(
        database,
        user_id,
        "quasarledger unlabelled renewal detail",
        _vector(0),
    )

    matches = await MemoryStore(database).recall_archival_memories(
        user_id,
        "quasarledger absentterm",
        limit=10,
        min_score=0.0,
        query_embedding=_vector(1),
        query_embedding_model=DEFAULT_EMBEDDING_MODEL,
    )

    assert {match.id for match in matches.matches} == {foreign_id, unlabelled_id}


@pytest.mark.parametrize("write_path", ["single", "batch"])
async def test_archival_add_preserves_separate_facts_with_identical_embeddings(
    memory_case: MemoryTestCase, monkeypatch: pytest.MonkeyPatch, write_path: str
) -> None:
    """Fails when a different fact whose vector is identical overwrites or reuses the stored row."""
    database, user_id = memory_case.database, memory_case.user_id

    async def embed(contents: list[str], *, model: str) -> list[list[float]]:
        return [_vector(0) for _ in contents]

    monkeypatch.setattr(prompt_memory, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(memory_service, "embed_memory_contents", embed)
    monkeypatch.setattr(memory_service, "invalidate_user_prompt_block_cache", lambda **_: None)
    meetings = ["Meeting with Alex on November 20.", "Meeting with Alex on November 25."]
    first = (await memory_service.create_memory(user_id, meetings[0], "archival")).memory
    if write_path == "single":
        second = (await memory_service.create_memory(user_id, meetings[1], "archival")).memory
    else:
        [second] = await memory_service.apply_memory_operations(
            user_id, [MemoryOperation(action="add", kind="archival", content=meetings[1])]
        )
    assert first.id != second.id
    assert {row.content for row in await MemoryStore(database).list_memories(user_id)} == set(meetings)


@pytest.mark.parametrize("write_path", ["single", "batch"])
@pytest.mark.parametrize("scope", ["user", "agent"])
async def test_exact_archival_repeat_keeps_source_and_expiry_and_stays_in_its_own_scope(
    memory_case: MemoryTestCase, monkeypatch: pytest.MonkeyPatch, write_path: str, scope: str
) -> None:
    """Fails when an exact archival repeat inserts a row or replaces the original's source, timestamp or expiry, or
    when rows in another agent, partition or lifetime are reused."""
    database, user_id = memory_case.database, memory_case.user_id

    async def embed(contents: list[str], *, model: str) -> list[list[float]]:
        return [_vector(0) for _ in contents]

    monkeypatch.setattr(prompt_memory, "get_database", AsyncMock(return_value=database))
    monkeypatch.setattr(memory_service, "embed_memory_contents", embed)
    monkeypatch.setattr(memory_service, "invalidate_user_prompt_block_cache", lambda **_: None)
    expiry = (utc_now_aware() + timedelta(days=14)).replace(microsecond=0)
    content = "Meeting with Alex on November 20."
    agent_id = str(uuid4()) if scope == "agent" else None
    existing = (
        await memory_service.create_memory(
            user_id,
            content,
            "archival",
            scope=scope,
            agent_id=agent_id,
            valid_until=expiry,
            source_conversation_id="original-source",
        )
    ).memory
    if write_path == "single":
        repeat = await memory_service.create_memory(
            user_id,
            content,
            "archival",
            scope=scope,
            agent_id=agent_id,
            valid_until=expiry,
            source_conversation_id="later-source",
        )
        assert repeat.outcome == "unchanged_duplicate"
        duplicate = repeat.memory
    else:
        [duplicate] = await memory_service.apply_memory_operations(
            user_id,
            [
                MemoryOperation(
                    action="add", kind="archival", scope=scope, agent_id=agent_id, content=content, valid_until=expiry
                )
            ],
            source_conversation_id="later-source",
        )
    assert duplicate.id == existing.id
    persisted = await MemoryStore(database).get_memory(user_id, existing.id)
    assert persisted is not None
    assert (persisted.valid_until, persisted.source_conversation_id, persisted.updated_at) == (
        expiry,
        "original-source",
        existing.updated_at,
    )
    other_agent = await memory_service.create_memory(
        user_id, content, "archival", scope="agent", agent_id=str(uuid4()), valid_until=expiry
    )
    other_partition = await memory_service.create_memory(
        user_id,
        content,
        "archival",
        scope=scope,
        agent_id=agent_id,
        valid_until=expiry,
        partition=MemoryScopePartition("external:test:separate"),
    )
    other_lifetime = await memory_service.create_memory(
        user_id, content, "archival", scope=scope, agent_id=agent_id, valid_until=expiry + timedelta(days=1)
    )
    assert [result.outcome for result in (other_agent, other_partition, other_lifetime)] == ["created"] * 3
    assert len({existing.id, other_agent.memory.id, other_partition.memory.id, other_lifetime.memory.id}) == 4


async def test_archival_duplicate_lookup_round_trips_stay_bounded_as_batch_grows(
    memory_case: MemoryTestCase,
) -> None:
    """Fails when the exact-duplicate lookup or the embedding write runs once per archival add."""
    database, user_id = memory_case.database, memory_case.user_id
    counts = []
    for size in (1, MAX_MEMORY_OPERATIONS):
        operations = [
            MemoryMutationData(
                action="add",
                kind="archival",
                content=f"distinct-{size}-{index}",
                content_embedding=_vector(0),
                content_embedding_model=DEFAULT_EMBEDDING_MODEL,
            )
            for index in range(size)
        ]
        with _capture_statements(database) as statements:
            await MemoryStore(database).apply_memory_operations(user_id, operations)
        counts.append(len(statements))
        assert sum("memory_duplicate_preload" in query for query in statements) == 1
        assert sum("memory_embedding_batch" in query for query in statements) == 1
    assert counts[0] == counts[1]


@pytest.mark.parametrize("owned_rows", [1, 1000])
async def test_filtered_archival_ranking_plan_is_scoped_and_complete(memory_case, owned_rows):
    """Exact recall and curator candidates survive a legal ANN-favoring planner profile."""
    from contextlib import asynccontextmanager

    from agentflow_core.memory.store import ARCHIVAL_VECTOR_SQL

    database, user_id = memory_case.database, memory_case.user_id
    foreign_owner = f"memory-filtered-other-{uuid4().hex}"
    near = _vector(0)
    target = _vector(0)
    target[1] = 0.3
    original_factory = database.async_session_factory
    async with original_factory() as session:
        await session.execute(
            text(
                "INSERT INTO memories (owner_user_id, scope, kind, content, "
                "content_embedding, content_embedding_model) "
                "SELECT :owner, 'user', 'archival', 'unrelated ballast ' || n, "
                "CAST(CAST(:embedding AS real[]) AS vector), :model "
                "FROM generate_series(1, 800) n"
            ),
            {"owner": foreign_owner, "embedding": near, "model": DEFAULT_EMBEDDING_MODEL},
        )
        await session.commit()
    [expected] = await _seed(
        database,
        user_id,
        [
            MemoryMutationData(
                action="add",
                kind="archival",
                content="sparse owner fact",
                content_embedding=target,
                content_embedding_model=DEFAULT_EMBEDDING_MODEL,
            )
        ],
    )

    if owned_rows > 1:
        async with original_factory() as session:
            await session.execute(
                text(
                    "INSERT INTO memories (owner_user_id, scope, kind, content, "
                    "content_embedding, content_embedding_model) "
                    "SELECT :owner, 'user', 'archival', 'owned ballast ' || n, "
                    "CAST(CAST(:embedding AS real[]) AS vector), :model "
                    "FROM generate_series(1, :count) n"
                ),
                {
                    "owner": user_id,
                    "embedding": _vector(1),
                    "model": DEFAULT_EMBEDDING_MODEL,
                    "count": owned_rows - 1,
                },
            )
            await session.commit()
    async with original_factory() as session:
        await session.execute(text("ANALYZE memories"))
        await session.commit()

    encouraged = False

    @asynccontextmanager
    async def scoped_factory():
        async with original_factory() as session:
            if encouraged:
                for setting in ("enable_seqscan", "enable_bitmapscan", "enable_sort"):
                    await session.execute(text(f"SET LOCAL {setting} = off"))
            yield session

    def plan_nodes(node):
        yield {key: node[key] for key in ("Node Type", "Index Name", "Actual Rows") if key in node}
        for child in node.get("Plans", []):
            yield from plan_nodes(child)

    try:
        from agentflow_core.memory.store import ARCHIVAL_SCOPE_CANDIDATES_SQL

        database.async_session_factory = scoped_factory
        params = {
            "user_id": user_id,
            "agent_id": None,
            "scope": "user",
            "query_embedding": near,
            "embedding_model": DEFAULT_EMBEDDING_MODEL,
            "scope_partition_key": None,
            "min_score": 0.5,
            "limit": 4,
        }
        for profile in ("default", "index_encouraged"):
            encouraged = profile == "index_encouraged"
            for label, sql in (("recall", ARCHIVAL_VECTOR_SQL), ("curation", ARCHIVAL_SCOPE_CANDIDATES_SQL)):
                async with scoped_factory() as session:
                    plan = await session.scalar(text("EXPLAIN (ANALYZE, FORMAT JSON) " + sql), params)
                nodes = list(plan_nodes(plan[0]["Plan"]))
                assert not any("hnsw" in node.get("Index Name", "") for node in nodes)
                print(
                    "[memory_ranking_plan]",
                    json.dumps(
                        {
                            "owned_rows": owned_rows,
                            "profile": profile,
                            "query": label,
                            "nodes": nodes,
                            "execution_ms": plan[0]["Execution Time"],
                        }
                    ),
                )
            recalled = await MemoryStore(database).recall_archival_memories(
                user_id,
                "lexically absent needle",
                limit=1,
                min_score=0.5,
                query_embedding=_vector(0),
                query_embedding_model=DEFAULT_EMBEDDING_MODEL,
            )
            assert [row.id for row in recalled.matches] == [expected.id]
            candidates = await MemoryStore(database).select_archival_candidates(
                user_id,
                scope="user",
                agent_id=None,
                query_embedding=_vector(0),
                query_embedding_model=DEFAULT_EMBEDDING_MODEL,
                limit=1,
            )
            assert [row.id for row in candidates] == [expected.id]
    finally:
        database.async_session_factory = original_factory
        async with original_factory() as session:
            await session.execute(text("DELETE FROM memories WHERE owner_user_id = :owner"), {"owner": foreign_owner})
            await session.commit()


@pytest.mark.parametrize("size", [1, 20])
async def test_prompt_core_read_batches_scopes_and_observes_committed_deletion(
    memory_case: MemoryTestCase, monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    """One live read preserves owner/partition/agent ceilings and policy toggles."""
    from agentflow_core.database.migration_models import Memory
    from agentflow_core.memory.prompt_memory import MemoryScopePartition

    database, user_id = memory_case.database, memory_case.user_id
    foreign_user = user_id + "-foreign"
    partition = MemoryScopePartition("prompt-partition")
    now = utc_now_aware()
    rows = []

    def row(content, **overrides):
        values = {
            "owner_user_id": user_id,
            "scope": "user",
            "kind": "core",
            "content": content,
            "scope_partition_key": partition.scope_partition_key,
            "created_at": now,
            "updated_at": now,
        }
        values.update(overrides)
        item = Memory(**values)
        rows.append(item)
        return item

    for i in range(size):
        row(f"user-{i}")
        row(f"agent-{i}", scope="agent", agent_id="agent-a")
    row("other-agent", scope="agent", agent_id="agent-b")
    row("other-partition", scope_partition_key="sibling-partition")
    row("other-user", owner_user_id=foreign_user)
    row("archival", kind="archival")
    row("expired", valid_until=now - timedelta(minutes=1))
    try:
        async with database.async_session_factory() as session:
            session.add_all(rows)
            await session.commit()
        monkeypatch.setattr(prompt_memory, "get_database", AsyncMock(return_value=database))
        expected_user = await MemoryStore(database).list_memories(
            user_id, scope="user", kind="core", scope_partition_key=partition.scope_partition_key
        )
        expected_agent = await MemoryStore(database).list_memories(
            user_id, scope="agent", agent_id="agent-a", kind="core", scope_partition_key=partition.scope_partition_key
        )
        expected_user = [memory for memory in expected_user if memory.valid_until is None]
        assert len(expected_user) == len(expected_agent) == size
        for include_user, include_agent, agent_id in [
            (True, True, "agent-a"),
            (True, False, "agent-a"),
            (False, True, "agent-a"),
            (False, False, "agent-a"),
            (True, True, None),
            (False, True, None),
        ]:
            with _capture_statements(database) as statements:
                actual = await prompt_memory.list_prompt_core_memories(
                    user_id,
                    agent_id=agent_id,
                    include_user_core=include_user,
                    include_agent_core=include_agent,
                    partition=partition,
                )
            assert actual == (expected_user if include_user else []) + (
                expected_agent if include_agent and agent_id else []
            )
            assert len(statements) == int(include_user or (include_agent and agent_id is not None))
            assert database.engine.pool.checkedout() == 0
        # A different transaction commits a forget; no cache invalidation is
        # needed before the next dispatch observes it.
        forgotten = expected_user[0]
        assert await MemoryStore(database).delete_memory(
            user_id, forgotten.id, scope_partition_key=partition.scope_partition_key
        )
        after = await prompt_memory.list_prompt_core_memories(
            user_id, agent_id="agent-a", include_user_core=True, include_agent_core=True, partition=partition
        )
        assert after == expected_user[1:] + expected_agent
    finally:
        async with database.async_session_factory() as session:
            await session.execute(text("DELETE FROM memories WHERE owner_user_id=:owner"), {"owner": foreign_user})
            await session.commit()
