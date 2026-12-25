"""Chunk publication on the migrated tenant ``kb_documents`` table.

Real PostgreSQL with pgvector, the migrated schema and the HNSW index. Embeddings
are deterministic, so every similarity is exact.
"""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from functools import partial
import json
import math
import uuid

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import event

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.database.connection import get_database
from agentflow_core.database.job_control.job_claim import BatchJobOwnership
from agentflow_core.knowledge.base import Document
from agentflow_core.knowledge.index_state import publish_rebuilt_index_state
from agentflow_core.knowledge.vectordb.pgvector_db import DocumentChunkBatch, PGVectorDB
from agentflow_core.knowledge_errors import VectorDBError
from agentflow_core.llm.embedding_dimensions import EmbeddingDimensionError
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.vector_store import ranked_chunks, tenant_asyncpg_dsn

pytestmark = [pytest.mark.integration, pytest.mark.database, pytest.mark.asyncio]

_STORAGE_DIM = 1536
# Bedrock Titan v2 returns 1024-dimension vectors.
_TITAN_DIM = 1024


def _unit(seed: int, dim: int) -> list[float]:
    vec = [math.sin(seed * 12.9898 + i * 78.233) for i in range(dim)]
    norm = math.sqrt(sum(x * x for x in vec))
    return [x / norm for x in vec]


async def _new_kb(tenant: str) -> str:
    kb = make_knowledge_base(name=f"write-path-{uuid.uuid4()}", description="Write path fixture", tenant=tenant)
    await kb.save_to_database()
    return kb.id


async def _publish(db: PGVectorDB, document_id: str, vectors: list[list[float]]) -> None:
    await db.add_document_chunks(
        document_id=document_id,
        chunks=[
            Document(id=f"{document_id}-{index}", content=f"{document_id} chunk {index}", metadata={})
            for index in range(len(vectors))
        ],
        embeddings=vectors,
        file_hash="0" * 64,
        s3_key=f"knowledge_bases/{db.kb_id}/{document_id}.md",
        source_file=f"{document_id}.md",
    )


@pytest_asyncio.fixture
async def tenant_conn(processing_tenant):
    """A raw connection to the migrated tenant database."""
    conn = await asyncpg.connect(tenant_asyncpg_dsn())
    try:
        yield conn
    finally:
        await conn.close()


async def test_publication_does_not_queue_behind_an_open_read_of_another_kb(processing_tenant, tenant_conn):
    """Review 19d R2: a publication takes only row locks on the shared table.

    A reader of one KB holds ACCESS SHARE on ``kb_documents`` for its whole
    transaction. Schema DDL in a publication (``ALTER TABLE`` takes ACCESS
    EXCLUSIVE, ``CREATE INDEX`` takes SHARE before either checks ``IF NOT
    EXISTS``) would wait behind that reader.
    """
    reader_kb, writer_kb = await _new_kb(processing_tenant), await _new_kb(processing_tenant)
    writer = PGVectorDB(embedding_model=DEFAULT_EMBEDDING_MODEL, kb_id=writer_kb)

    async with tenant_conn.transaction():
        await tenant_conn.fetchval("SELECT count(*) FROM kb_documents WHERE kb_id = $1::uuid", reader_kb)
        await asyncio.wait_for(_publish(writer, "policy", [_unit(1, _STORAGE_DIM)]), timeout=10)

    assert await writer.document_count() == 1


async def test_open_publication_leaves_other_publications_and_searches_unblocked(processing_tenant, tenant_conn):
    """Review 19d R2b: while one KB's publication transaction is open, the tenant's other KBs publish and search."""
    first_kb, second_kb, searched_kb = [await _new_kb(processing_tenant) for _ in range(3)]
    searched = PGVectorDB(embedding_model=DEFAULT_EMBEDDING_MODEL, kb_id=searched_kb)
    await _publish(searched, "handbook", [_unit(2, _STORAGE_DIM)])
    second = PGVectorDB(embedding_model=DEFAULT_EMBEDDING_MODEL, kb_id=second_kb)

    first = PGVectorDB(embedding_model=DEFAULT_EMBEDDING_MODEL, kb_id=first_kb)
    observed: list[str] = []
    insert = first._insert_prepared_document_chunk_batch

    async def insert_then_work_elsewhere(conn, batches, existing_created_at):
        await insert(conn, batches, existing_created_at)
        rows = await tenant_conn.fetch(
            "SELECT mode FROM pg_locks WHERE relation = 'kb_documents'::regclass AND pid = $1", conn.get_server_pid()
        )
        observed.extend(row["mode"] for row in rows)
        await asyncio.wait_for(_publish(second, "guide", [_unit(3, _STORAGE_DIM)]), timeout=10)
        results = await asyncio.wait_for(
            ranked_chunks(searched, search_type="semantic", query_embedding=_unit(2, _STORAGE_DIM), top_k=1),
            timeout=10,
        )
        assert [doc.metadata["document_id"] for doc, _score in results] == ["handbook"]

    first._insert_prepared_document_chunk_batch = insert_then_work_elsewhere
    await _publish(first, "policy", [_unit(1, _STORAGE_DIM)])

    assert set(observed) == {"AccessShareLock", "RowExclusiveLock"}
    assert await second.document_count() == 1


async def test_narrower_model_vectors_are_zero_extended_and_searchable(processing_tenant, tenant_conn):
    """A 1024-dimension model (Bedrock Titan v2) indexes and searches through the fixed 1536 column."""
    kb_id = await _new_kb(processing_tenant)
    db = PGVectorDB(embedding_model=DEFAULT_EMBEDDING_MODEL, kb_id=kb_id)
    stored = _unit(7, _TITAN_DIM)
    await _publish(db, "titan", [stored, _unit(8, _TITAN_DIM)])

    row = await tenant_conn.fetchrow(
        "SELECT vector_dims(embedding) AS width, embedding::text AS literal FROM kb_documents "
        "WHERE kb_id = $1::uuid AND chunk_index = 0",
        kb_id,
    )
    values = [float(value) for value in row["literal"].strip("[]").split(",")]
    assert row["width"] == _STORAGE_DIM
    assert values[_TITAN_DIM:] == [0.0] * (_STORAGE_DIM - _TITAN_DIM)
    assert values[:_TITAN_DIM] == pytest.approx(stored, abs=1e-6)

    results = await ranked_chunks(db, search_type="semantic", query_embedding=stored, top_k=1)
    assert [(doc.metadata["chunk_index"], round(score, 5)) for doc, score in results] == [(0, 1.0)]


async def test_vectors_wider_than_the_column_are_rejected_on_write_and_search(processing_tenant):
    db = PGVectorDB(embedding_model=DEFAULT_EMBEDDING_MODEL, kb_id=await _new_kb(processing_tenant))

    with pytest.raises(EmbeddingDimensionError, match="does not fit the 1536-dimension storage column"):
        await _publish(db, "wide", [_unit(1, 3072)])
    with pytest.raises(VectorDBError, match="cannot be searched"):
        await ranked_chunks(db, search_type="semantic", query_embedding=_unit(1, 3072), top_k=1)
    assert await db.document_count() == 0


@pytest.mark.parametrize("edited_during_rebuild", [False, True])
async def test_claimed_rebuild_clears_needs_reindex_only_for_the_settings_it_built(
    processing_tenant, tenant_conn, edited_during_rebuild
):
    kb_id = await _new_kb(processing_tenant)
    built, edited = "a" * 64, "b" * 64
    await tenant_conn.execute(
        "UPDATE knowledge_bases SET config = jsonb_set(jsonb_set(config, '{cache_fingerprint}', to_jsonb($2::text)), "
        "'{source_config,needs_reindex}', 'true'::jsonb) WHERE id = $1::uuid",
        kb_id,
        edited if edited_during_rebuild else built,
    )
    job_id, token = f"kb-reindex-{uuid.uuid4()}", uuid.uuid4()
    await tenant_conn.execute(
        "INSERT INTO batch_jobs (id, status, metadata, claim_token, claim_generation, claim_owner_id, started_at, "
        "claim_started_at, lease_expires_at, heartbeat_at) "
        "VALUES ($1, 'processing', jsonb_build_object('operation', 'kb_reindex', "
        "'config', jsonb_build_object('kb_id', $2::text)), $3, 1, 'write-path-test', now(), now(), "
        "now() + interval '1 hour', now())",
        job_id,
        kb_id,
        token,
    )
    ownership = BatchJobOwnership(
        job_id=job_id,
        token=token,
        generation=1,
        owner_id="write-path-test",
        lease_expires_at=datetime.now(timezone.utc) + timedelta(hours=1),
    )
    db = PGVectorDB(embedding_model=DEFAULT_EMBEDDING_MODEL, kb_id=kb_id)
    try:
        await db.replace_all_document_chunks(
            [
                DocumentChunkBatch(
                    document_id="policy",
                    chunks=[Document(id="policy-0", content="Rebuilt policy", metadata={})],
                    embeddings=[_unit(1, _STORAGE_DIM)],
                    file_hash="0" * 64,
                    source_file="policy.md",
                    s3_key=f"knowledge_bases/{kb_id}/policy.md",
                )
            ],
            job_ownership=ownership,
            publish_index_state=partial(
                publish_rebuilt_index_state,
                kb_id=kb_id,
                source_files=["policy.md"],
                chunkless_source_files=[],
                built_cache_fingerprint=built,
            ),
        )
        config = json.loads(await tenant_conn.fetchval("SELECT config FROM knowledge_bases WHERE id = $1::uuid", kb_id))
    finally:
        await tenant_conn.execute("DELETE FROM batch_jobs WHERE id = $1", job_id)

    assert config["source_paths"] == ["policy.md"]
    assert config["source_config"]["processing_status"] == "ready"
    assert config["source_config"].get("needs_reindex") is (True if edited_during_rebuild else None)


async def test_vector_store_reads_lease_the_tenant_engine_pool(processing_tenant):
    """Fails when the vector layer reads through a connection outside the tenant engine's pool and admission."""
    db = PGVectorDB(embedding_model=DEFAULT_EMBEDDING_MODEL, kb_id=await _new_kb(processing_tenant))
    engine = (await get_database()).engine
    checkouts: list[object] = []

    def record_checkout(dbapi_connection, _record, _proxy) -> None:
        checkouts.append(dbapi_connection)

    event.listen(engine.sync_engine, "checkout", record_checkout)
    try:
        assert await db.document_count() == 0
    finally:
        event.remove(engine.sync_engine, "checkout", record_checkout)

    assert len(checkouts) == 1


async def test_chunk_identities_are_stored_and_read_only_from_their_columns(processing_tenant, tenant_conn):
    """Fails when chunk metadata stores copies of, or overrides, the four chunk identity columns."""
    kb_id = await _new_kb(processing_tenant)
    db = PGVectorDB(embedding_model=DEFAULT_EMBEDDING_MODEL, kb_id=kb_id)
    stale = {"document_id": "stale", "chunk_index": 7, "source_file": "stale.md", "s3_key": "stale", "team": "ops"}
    await db.add_document_chunks(
        document_id="policy",
        chunks=[Document(id="policy-0", content="Policy text", metadata=stale)],
        embeddings=[_unit(1, _STORAGE_DIM)],
        file_hash="0" * 64,
        s3_key=f"knowledge_bases/{kb_id}/policy.md",
        source_file="policy.md",
    )

    stored = await tenant_conn.fetchval("SELECT chunk_metadata FROM kb_documents WHERE kb_id = $1::uuid", kb_id)
    [(document, _score)] = await ranked_chunks(
        db, search_type="semantic", query_embedding=_unit(1, _STORAGE_DIM), top_k=1
    )

    assert json.loads(stored) == {"team": "ops"}
    assert {key: document.metadata[key] for key in ("document_id", "chunk_index", "source_file", "s3_key", "team")} == {
        "document_id": "policy",
        "chunk_index": 0,
        "source_file": "policy.md",
        "s3_key": f"knowledge_bases/{kb_id}/policy.md",
        "team": "ops",
    }
