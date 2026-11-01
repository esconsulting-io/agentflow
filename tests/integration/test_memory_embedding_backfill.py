"""Real-Postgres coverage for the staged embedding-provenance rollout."""

from __future__ import annotations

from collections.abc import AsyncIterator
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from framework.database.base import MemoryMutationData
from framework.database.connection import parse_database_url
from framework.database.postgresql import PostgreSQLDatabase
from framework.memory.embedding import MEMORY_EMBEDDING_MODEL
from scripts import backfill_memory_embeddings

pytestmark = [
    pytest.mark.integration,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]


def _vector(position: int) -> str:
    values = [0.0] * 1536
    values[position] = 1.0
    return "[" + ",".join(str(value) for value in values) + "]"


@pytest.fixture
async def provenance_case() -> AsyncIterator[SimpleNamespace]:
    database = PostgreSQLDatabase(parse_database_url(os.environ["DATABASE_URL"]))
    await database.initialize()
    owner_user_id = f"memory-provenance-{uuid4().hex}"
    try:
        yield SimpleNamespace(database=database, owner_user_id=owner_user_id)
    finally:
        async with database.async_session_factory() as session:
            await session.execute(
                text("DELETE FROM memories WHERE owner_user_id = :owner_user_id"),
                {"owner_user_id": owner_user_id},
            )
            await session.commit()
        await database.close()


async def _insert_memory(
    case: SimpleNamespace,
    content: str,
    *,
    kind: str = "archival",
    embedding: str | None = None,
    embedding_model: str | None = None,
    deleted: bool = False,
    memory_id: UUID | None = None,
    owner_user_id: str | None = None,
    scope_partition_key: str | None = None,
) -> UUID:
    memory_id = memory_id or uuid4()
    async with case.database.async_session_factory() as session:
        await session.execute(
            text(
                """
                INSERT INTO memories (
                    id, owner_user_id, scope, kind, content, scope_partition_key,
                    content_embedding, content_embedding_model,
                    created_at, updated_at, deleted_at
                ) VALUES (
                    :id, :owner_user_id, 'user', :kind, :content, :scope_partition_key,
                    CAST(:embedding AS vector), :embedding_model,
                    CURRENT_TIMESTAMP, CURRENT_TIMESTAMP,
                    CASE WHEN :deleted THEN CURRENT_TIMESTAMP ELSE NULL END
                )
                """
            ),
            {
                "id": memory_id,
                "owner_user_id": owner_user_id or case.owner_user_id,
                "kind": kind,
                "content": content,
                "scope_partition_key": scope_partition_key,
                "embedding": embedding,
                "embedding_model": embedding_model,
                "deleted": deleted,
            },
        )
        await session.commit()
    return memory_id


async def test_backfill_executes_real_sql_and_counts_only_committed_updates(
    provenance_case: SimpleNamespace,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    case = provenance_case
    missing_id = await _insert_memory(case, "missing vector")
    second_missing_id = await _insert_memory(case, "second missing vector")
    wrong_id = await _insert_memory(
        case,
        "wrong model",
        embedding=_vector(1),
        embedding_model="cohere/embed-english-v3.0",
    )
    correct_id = await _insert_memory(
        case,
        "already current",
        embedding=_vector(2),
        embedding_model=MEMORY_EMBEDDING_MODEL,
    )
    stale_id = await _insert_memory(
        case,
        "stale before embedding",
        memory_id=UUID("00000000-0000-4000-8000-000000000001"),
    )
    deleted_during_id = await _insert_memory(
        case,
        "deleted during embedding",
        memory_id=UUID("00000000-0000-4000-8000-000000000002"),
    )
    core_during_id = await _insert_memory(case, "converted during embedding")
    core_id = await _insert_memory(case, "core row", kind="core")
    deleted_id = await _insert_memory(case, "deleted archival", deleted=True)

    async with case.database.async_session_factory() as session:
        before_updated_at = dict(
            (
                await session.execute(
                    text("SELECT id, updated_at FROM memories WHERE owner_user_id = :owner_user_id"),
                    {"owner_user_id": case.owner_user_id},
                )
            ).all()
        )

    first_embedding_call = True

    async def embed(contents: list[str], *, model: str) -> list[list[float]]:
        nonlocal first_embedding_call
        if first_embedding_call:
            first_embedding_call = False
            async with case.database.async_session_factory() as session:
                await session.execute(
                    text(
                        """
                        UPDATE memories
                        SET content = CASE
                                WHEN id = :stale_id THEN 'stale after embedding'
                                ELSE content
                            END,
                            kind = CASE WHEN id = :core_id THEN 'core' ELSE kind END,
                            deleted_at = CASE WHEN id = :deleted_id THEN CURRENT_TIMESTAMP ELSE deleted_at END
                        WHERE id IN (:stale_id, :core_id, :deleted_id)
                        """
                    ),
                    {"stale_id": stale_id, "core_id": core_during_id, "deleted_id": deleted_during_id},
                )
                await session.commit()
        return [[1.0] + [0.0] * 1535 for _content in contents]

    monkeypatch.setattr(backfill_memory_embeddings, "get_database", AsyncMock(return_value=case.database))
    monkeypatch.setattr(backfill_memory_embeddings, "embed_memory_contents", embed)
    assert await backfill_memory_embeddings.run(apply=True, owner_user_id=case.owner_user_id, batch_size=2) == 0
    apply_output = capsys.readouterr().out
    assert "embedded_total=4" in apply_output
    assert "archival_rows_requiring_embedding=0" in apply_output

    async with case.database.async_session_factory() as session:
        rows = (
            await session.execute(
                text(
                    """
                    SELECT id, content, content_embedding IS NOT NULL, content_embedding_model
                    FROM memories
                    WHERE owner_user_id = :owner_user_id
                    """
                ),
                {"owner_user_id": case.owner_user_id},
            )
        ).all()
    by_id = {row[0]: row[1:] for row in rows}
    assert by_id[missing_id][1:] == (True, MEMORY_EMBEDDING_MODEL)
    assert by_id[second_missing_id][1:] == (True, MEMORY_EMBEDDING_MODEL)
    assert by_id[wrong_id][1:] == (True, MEMORY_EMBEDDING_MODEL)
    assert by_id[correct_id][1:] == (True, MEMORY_EMBEDDING_MODEL)
    assert by_id[stale_id] == ("stale after embedding", True, MEMORY_EMBEDDING_MODEL)
    assert by_id[deleted_during_id][1:] == (False, None)
    assert by_id[core_during_id][1:] == (False, None)
    assert by_id[core_id][1:] == (False, None)
    assert by_id[deleted_id][1:] == (False, None)

    async with case.database.async_session_factory() as session:
        after_updated_at = dict(
            (
                await session.execute(
                    text("SELECT id, updated_at FROM memories WHERE owner_user_id = :owner_user_id"),
                    {"owner_user_id": case.owner_user_id},
                )
            ).all()
        )
    assert after_updated_at == before_updated_at

    assert await backfill_memory_embeddings.run(apply=False, owner_user_id=case.owner_user_id) == 0
    assert capsys.readouterr().out.splitlines() == [
        "archival_rows_requiring_embedding=0",
        "dry_run=true (pass --apply to persist embeddings)",
    ]


@pytest.mark.parametrize("dedup_threshold", [None, 0.92])
async def test_new_labelled_writes_coexist_with_unlabelled_legacy_rows(
    provenance_case: SimpleNamespace,
    dedup_threshold: float | None,
) -> None:
    case = provenance_case
    pending_id = await _insert_memory(case, "unlabelled legacy row")

    created = (
        await case.database.create_memory(
            case.owner_user_id,
            "user",
            None,
            "archival",
            "new archival row",
            content_embedding=[1.0] + [0.0] * 1535,
            content_embedding_model=MEMORY_EMBEDDING_MODEL,
            archival_dedup_threshold=dedup_threshold,
        )
    ).memory

    async with case.database.async_session_factory() as session:
        rows = {
            row.id: row.content_embedding_model
            for row in (
                await session.execute(
                    text(
                        "SELECT id::text AS id, content_embedding_model "
                        "FROM memories WHERE owner_user_id = :owner_user_id"
                    ),
                    {"owner_user_id": case.owner_user_id},
                )
            )
        }
    assert rows[str(pending_id)] is None
    assert rows[str(created.id)] == MEMORY_EMBEDDING_MODEL


async def test_batch_and_update_writes_continue_while_backfill_is_pending(
    provenance_case: SimpleNamespace,
) -> None:
    case = provenance_case
    pending_id = await _insert_memory(case, "unlabelled legacy row")
    target_id = await _insert_memory(
        case,
        "existing labelled row",
        embedding=_vector(1),
        embedding_model=MEMORY_EMBEDDING_MODEL,
    )

    [created] = await case.database.apply_memory_operations(
        case.owner_user_id,
        [
            MemoryMutationData(
                action="add",
                kind="archival",
                content="new archival row",
                content_embedding=[1.0] + [0.0] * 1535,
                content_embedding_model=MEMORY_EMBEDDING_MODEL,
            )
        ],
        archival_dedup_threshold=None,
    )
    updated = await case.database.update_memory(
        case.owner_user_id,
        str(target_id),
        content="updated labelled row",
        content_embedding=[0.0, 1.0] + [0.0] * 1534,
        content_embedding_model=MEMORY_EMBEDDING_MODEL,
    )
    assert updated is not None

    async with case.database.async_session_factory() as session:
        rows = {
            row.id: (row.content, row.content_embedding_model)
            for row in (
                await session.execute(
                    text(
                        "SELECT id::text AS id, content, content_embedding_model "
                        "FROM memories WHERE owner_user_id = :owner_user_id"
                    ),
                    {"owner_user_id": case.owner_user_id},
                )
            )
        }
    assert rows[str(pending_id)] == ("unlabelled legacy row", None)
    assert rows[str(created.id)] == ("new archival row", MEMORY_EMBEDDING_MODEL)
    assert rows[str(target_id)] == ("updated labelled row", MEMORY_EMBEDDING_MODEL)


async def test_archival_storage_guards_require_exact_embedding_provenance(
    provenance_case: SimpleNamespace,
) -> None:
    case = provenance_case
    target_id = await _insert_memory(
        case,
        "labelled target",
        embedding=_vector(0),
        embedding_model=MEMORY_EMBEDDING_MODEL,
    )

    with pytest.raises(ValueError, match="must carry embedding provenance"):
        await case.database.create_memory(
            case.owner_user_id,
            "user",
            None,
            "archival",
            "missing provenance",
        )

    with pytest.raises(ValueError, match="must carry embedding provenance"):
        await case.database.apply_memory_operations(
            case.owner_user_id,
            [MemoryMutationData(action="add", kind="archival", content="missing provenance")],
        )

    with pytest.raises(ValueError, match="must carry embedding provenance"):
        await case.database.apply_memory_operations(
            case.owner_user_id,
            [
                MemoryMutationData(
                    action="update",
                    id=str(target_id),
                    content="must not be committed",
                )
            ],
        )

    preserved = await case.database.get_memory(case.owner_user_id, str(target_id))
    assert preserved is not None
    assert preserved.content == "labelled target"


async def test_storage_guards_reject_partial_or_mixed_embedding_identity(
    provenance_case: SimpleNamespace,
) -> None:
    case = provenance_case
    vector = [1.0] + [0.0] * 1535

    for embedding, model in (
        (vector, None),
        (None, MEMORY_EMBEDDING_MODEL),
    ):
        with pytest.raises(ValueError, match="written or cleared together"):
            await case.database.create_memory(
                case.owner_user_id,
                "user",
                None,
                "core",
                "pair mismatch",
                content_embedding=embedding,
                content_embedding_model=model,
            )
        with pytest.raises(ValueError, match="written or cleared together"):
            await case.database.update_memory(
                case.owner_user_id,
                str(uuid4()),
                content="pair mismatch",
                content_embedding=embedding,
                content_embedding_model=model,
            )
        with pytest.raises(ValueError, match="written or cleared together"):
            await case.database.apply_memory_operations(
                case.owner_user_id,
                [
                    MemoryMutationData(
                        action="add",
                        kind="core",
                        content="pair mismatch",
                        content_embedding=embedding,
                        content_embedding_model=model,
                    )
                ],
            )

    with pytest.raises(ValueError, match="cannot mix embedding models"):
        await case.database.apply_memory_operations(
            case.owner_user_id,
            [
                MemoryMutationData(
                    action="add",
                    kind="archival",
                    content="first model",
                    content_embedding=vector,
                    content_embedding_model=MEMORY_EMBEDDING_MODEL,
                ),
                MemoryMutationData(
                    action="add",
                    kind="archival",
                    content="second model",
                    content_embedding=vector,
                    content_embedding_model="cohere/embed-english-v3.0",
                ),
            ],
        )
