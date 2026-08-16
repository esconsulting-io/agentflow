"""Real-Postgres contracts for batched sleep-time memory persistence."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
import os
from unittest.mock import AsyncMock, patch
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.exc import SQLAlchemyError

from framework.database.base import MemoryData, MemoryMutationData
from framework.database.connection import parse_database_url
from framework.database.postgresql import PostgreSQLDatabase
from framework.memory import memory_service
from framework.memory.memory_service import MAX_MEMORY_OPERATIONS, MemoryOperation

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


@dataclass(frozen=True)
class MemoryTestCase:
    database: PostgreSQLDatabase
    user_id: str


def _vector(position: int) -> list[float]:
    vector = [0.0] * 1536
    vector[position] = 1.0
    return vector


@pytest.fixture
async def memory_case() -> AsyncIterator[MemoryTestCase]:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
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
def _capture_statements(database: PostgreSQLDatabase) -> Iterator[list[str]]:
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
    database: PostgreSQLDatabase,
    user_id: str,
    operations: list[MemoryMutationData],
) -> list[MemoryData]:
    return await database.apply_memory_operations(user_id, operations)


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
            MemoryMutationData(action="add", kind="archival", content="clear my vector", content_embedding=_vector(1)),
            MemoryMutationData(action="add", kind="core", content="delete me"),
            MemoryMutationData(
                action="add", kind="archival", content="existing duplicate", content_embedding=matching_vector
            ),
        ],
    )
    update_id, clear_id, delete_id, redirect_id = (row.id for row in seeded)
    operations = [
        MemoryOperation(action="add", kind="core", content="new core"),
        MemoryOperation(action="update", id=update_id, content="updated core"),
        MemoryOperation(action="update", id=clear_id, kind="core"),
        MemoryOperation(action="delete", id=delete_id),
        MemoryOperation(action="add", kind="archival", content="first duplicate phrasing"),
        MemoryOperation(action="add", kind="archival", content="second duplicate phrasing"),
    ]

    with (
        _capture_statements(database) as statements,
        patch.object(memory_service, "get_database", new=AsyncMock(return_value=database)),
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
        "first duplicate phrasing",
        "second duplicate phrasing",
    ]
    assert results[3].id == redirect_id
    assert results[4].id != redirect_id

    # The variable-size loops are gone: one target preload, one ANN batch, one
    # transactional target lock, and one embedding UPDATE for the whole payload.
    assert sum("memory_target_preload" in statement for statement in statements) == 1
    assert sum("memory_batch_dedup" in statement for statement in statements) == 1
    assert sum("SET LOCAL hnsw.ef_search" in statement for statement in statements) == 1
    assert sum("memory_target_lock" in statement for statement in statements) == 1
    assert sum("memory_embedding_batch" in statement for statement in statements) == 1

    rows = await database.list_memories(user_id)
    by_id = {row.id: row for row in rows}
    assert delete_id not in by_id
    assert by_id[update_id].content == "updated core"
    assert by_id[clear_id].kind == "core"
    assert by_id[redirect_id].content == "first duplicate phrasing"
    assert {row.content for row in rows} >= {"new core", "second duplicate phrasing"}

    async with database.async_session_factory() as session:
        embedding_rows = (
            await session.execute(
                text(
                    """
                    SELECT id::text, content_embedding IS NULL AS embedding_is_null
                    FROM memories
                    WHERE owner_user_id = :owner_user_id
                    """
                ),
                {"owner_user_id": user_id},
            )
        ).all()
    embedding_is_null = dict(embedding_rows)
    assert embedding_is_null[clear_id] is True
    assert embedding_is_null[redirect_id] is False
    assert embedding_is_null[results[4].id] is False


async def test_duplicate_targets_fail_before_any_database_query(memory_case: MemoryTestCase) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    [existing] = await _seed(
        database,
        user_id,
        [MemoryMutationData(action="add", kind="core", content="preserve me")],
    )

    with (
        _capture_statements(database) as statements,
        patch.object(memory_service, "get_database", new=AsyncMock(return_value=database)),
        pytest.raises(ValueError, match="duplicate memory operation"),
    ):
        await memory_service.apply_memory_operations(
            user_id,
            [
                MemoryOperation(action="update", id=existing.id, content="changed"),
                MemoryOperation(action="delete", id=existing.id),
            ],
        )

    assert statements == []
    persisted = await database.get_memory(user_id, existing.id)
    assert persisted is not None
    assert persisted.content == "preserve me"


async def test_vanished_dedup_redirect_falls_back_to_insert(
    memory_case: MemoryTestCase,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    [stale] = await _seed(
        database,
        user_id,
        [MemoryMutationData(action="add", kind="archival", content="stale", content_embedding=_vector(0))],
    )
    assert await database.delete_memory(user_id, stale.id) is True

    async def return_vanished_target(_user_id, probes):
        assert len(probes) == 1
        return {probes[0].operation_index: (stale.id, 0.99)}

    monkeypatch.setattr(database, "find_nearest_archival_batch", return_vanished_target)
    with (
        patch.object(memory_service, "get_database", new=AsyncMock(return_value=database)),
        patch.object(memory_service, "embed_memory_contents", new=AsyncMock(return_value=[_vector(0)])),
        patch.object(memory_service, "invalidate_user_prompt_block_cache"),
    ):
        [inserted] = await memory_service.apply_memory_operations(
            user_id,
            [MemoryOperation(action="add", kind="archival", content="replacement fact")],
        )

    assert inserted.id != stale.id
    assert inserted.content == "replacement fact"
    assert [row.id for row in await database.list_memories(user_id)] == [inserted.id]


async def test_safe_operation_cap_rejects_before_database_access(memory_case: MemoryTestCase) -> None:
    database, user_id = memory_case.database, memory_case.user_id
    operations = [
        MemoryOperation(action="add", kind="core", content=f"fact {index}")
        for index in range(MAX_MEMORY_OPERATIONS + 1)
    ]

    with (
        _capture_statements(database) as statements,
        patch.object(memory_service, "get_database", new=AsyncMock(return_value=database)),
        pytest.raises(ValueError, match="memory operations cannot exceed 20 items"),
    ):
        await memory_service.apply_memory_operations(user_id, operations)

    assert statements == []
    assert await database.count_memories(user_id) == 0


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
        await database.apply_memory_operations(
            user_id,
            [
                MemoryMutationData(action="update", id=seeded[0].id, content="must roll back"),
                MemoryMutationData(action="delete", id=seeded[1].id),
                # A one-dimensional vector cannot be assigned to vector(1536).
                MemoryMutationData(action="add", kind="archival", content="must not insert", content_embedding=[1.0]),
            ],
        )

    rows = await database.list_memories(user_id)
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
            MemoryMutationData(action="add", kind="archival", content="user fact", content_embedding=vector),
            MemoryMutationData(
                action="add",
                kind="archival",
                scope="agent",
                agent_id=agent_a,
                content="agent A fact",
                content_embedding=vector,
            ),
        ],
    )

    visible_to_a = await database.recall_archival_memories(
        user_id,
        "",
        agent_id=agent_a,
        limit=10,
        query_embedding=None,
    )
    visible_to_b = await database.recall_archival_memories(
        user_id,
        "",
        agent_id=agent_b,
        limit=10,
        query_embedding=None,
    )
    visible_to_other_user = await database.recall_archival_memories(
        other_user_id,
        "",
        agent_id=agent_a,
        limit=10,
        query_embedding=None,
    )

    assert [(match.scope, match.agent_id, match.content) for match in visible_to_a] == [
        ("user", None, "user fact"),
        ("agent", agent_a, "agent A fact"),
    ]
    assert [(match.scope, match.agent_id, match.content) for match in visible_to_b] == [("user", None, "user fact")]
    assert visible_to_other_user is None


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
            ),
            MemoryMutationData(
                action="add",
                kind="archival",
                content="orthogonal vector",
                content_embedding=_vector(1),
            ),
        ],
    )

    matches = await database.recall_archival_memories(
        user_id,
        "no lexical overlap",
        limit=10,
        min_score=0.99,
        query_embedding=_vector(0),
    )

    assert [match.content for match in matches] == ["matching vector"]
