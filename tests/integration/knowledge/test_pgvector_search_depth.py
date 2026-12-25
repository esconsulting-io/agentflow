"""Hybrid KB search fuses lists of equal depth under a statement bound (audit CQ-099)."""

from contextlib import asynccontextmanager
import math

import pytest

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.knowledge.base import Document
from agentflow_core.knowledge.vectordb import pgvector_db
from agentflow_core.knowledge.vectordb.pgvector_db import ChunkSearchTarget, PGVectorDB, search_chunks
from tests.fixtures.vector_store import new_knowledge_base_id

pytestmark = [pytest.mark.usefixtures("requires_database")]

_DIM = 1536


def _unit(seed: int) -> list[float]:
    vec = [math.sin(seed * 12.9898 + i * 78.233) for i in range(_DIM)]
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


async def _kb_with_matching_chunks(tenant: str, count: int) -> PGVectorDB:
    db = PGVectorDB(
        embedding_model=DEFAULT_EMBEDDING_MODEL, kb_id=await new_knowledge_base_id(tenant, name="search-depth")
    )
    await db.add_document_chunks(
        document_id="d1",
        chunks=[
            Document(id=f"c{i}", content=f"alpha shared term {i}", metadata={"document_uuid": "u1", "chunk_index": i})
            for i in range(count)
        ],
        embeddings=[_unit(i + 2) for i in range(count)],
        file_hash="h",
        source_file="f.txt",
        s3_key=f"knowledge_bases/{db.kb_id}/source.txt",
    )
    return db


def _target(db: PGVectorDB) -> ChunkSearchTarget:
    return ChunkSearchTarget(
        kb_id=db.kb_id,
        embedding_space=DEFAULT_EMBEDDING_MODEL,
        query_embeddings=(_unit(1),),
        vector_fields=(),
        title_alpha=0.0,
        field_alphas={},
        denied_resource_ids=(),
    )


@pytest.mark.asyncio
@pytest.mark.database
@pytest.mark.integration
async def test_every_ranked_list_is_cut_to_the_requested_depth(processing_tenant):
    """Fails when the semantic list keeps its whole candidate pool, outweighing the keyword list in rank fusion."""
    db = await _kb_with_matching_chunks(processing_tenant, 20)

    ranked_lists = await search_chunks(
        [_target(db)],
        queries=["alpha"],
        search_type="hybrid",
        alpha=0.5,
        limit=3,
        threshold=0.0,
        metadata_filters=None,
    )

    assert [(branch, len(results)) for branch, results in ranked_lists] == [("semantic", 3), ("keyword", 3)]


@pytest.mark.asyncio
@pytest.mark.database
@pytest.mark.integration
async def test_the_search_statement_runs_under_the_vector_search_timeout(processing_tenant, monkeypatch):
    """Fails when an HNSW walk can run past the retrieval tool's budget with no Postgres statement bound."""
    db = await _kb_with_matching_chunks(processing_tenant, 2)
    seen: list[str] = []
    acquire = pgvector_db.tenant_asyncpg_connection

    class _Observed:
        def __init__(self, conn):
            self._conn = conn

        def __getattr__(self, name):
            return getattr(self._conn, name)

        async def fetch(self, sql, *args):
            seen.append(await self._conn.fetchval("SELECT current_setting('statement_timeout')"))
            return await self._conn.fetch(sql, *args)

    @asynccontextmanager
    async def observed():
        async with acquire() as conn:
            yield _Observed(conn)

    monkeypatch.setattr(pgvector_db, "tenant_asyncpg_connection", observed)
    await search_chunks(
        [_target(db)],
        queries=["alpha"],
        search_type="hybrid",
        alpha=0.5,
        limit=2,
        threshold=0.0,
        metadata_filters=None,
    )

    assert seen == ["30s"]
