"""Deterministic PostgreSQL full-text-search integration coverage.

The previous suite initialized empty knowledge bases and treated empty result
sets as success or availability skips. These tests seed exact rows, exercise
real PostgreSQL FTS, and assert the behavior the adapter promises.
"""

import math
import os
import uuid

import pytest

from framework.knowledge.base import Document
from framework.knowledge.vectordb.pgvector_db import PGVectorDB

pytestmark = [
    pytest.mark.integration,
    pytest.mark.knowledge,
    pytest.mark.database,
    pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="DATABASE_URL required"),
]

_EMBEDDING_DIM = 16


def _unit_vector(seed: int) -> list[float]:
    vector = [math.sin(seed * 12.9898 + index * 78.233) for index in range(_EMBEDDING_DIM)]
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


async def _fresh_database() -> PGVectorDB:
    database_url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    database = PGVectorDB(
        dsn=database_url,
        table_name=f"test_fts_{uuid.uuid4().hex[:12]}",
        kb_id=str(uuid.uuid4()),
        embedding_dim=_EMBEDDING_DIM,
    )
    await database._bootstrap()
    return database


async def _seed_documents(database: PGVectorDB, documents: list[Document]) -> None:
    await database.add_document_chunks(
        document_id=str(uuid.uuid4()),
        chunks=documents,
        embeddings=[_unit_vector(index + 1) for index in range(len(documents))],
        file_hash=uuid.uuid4().hex,
        source_file=f"{uuid.uuid4().hex}.txt",
        s3_key=f"knowledge_bases/{database.kb_id}/{uuid.uuid4().hex}.txt",
    )


async def _drop_test_table(database: PGVectorDB) -> None:
    await database._ensure_pool()
    async with database._pool.acquire() as connection:
        await connection.execute(f"DROP TABLE IF EXISTS {database.table_name}")


@pytest.mark.asyncio
async def test_keyword_search_is_case_insensitive_and_uses_english_stemming() -> None:
    database = await _fresh_database()
    matching_content = "The operations team is running the quarterly onboarding workshop."

    try:
        await _seed_documents(
            database,
            [
                Document(
                    id=str(uuid.uuid4()),
                    content=matching_content,
                    metadata={"document_uuid": str(uuid.uuid4()), "chunk_index": 0},
                ),
                Document(
                    id=str(uuid.uuid4()),
                    content="The finance team published its annual budget.",
                    metadata={"document_uuid": str(uuid.uuid4()), "chunk_index": 1},
                ),
            ],
        )

        lowercase = await database._keyword_search("run", top_k=10)
        uppercase = await database._keyword_search("RUN", top_k=10)

        assert len(lowercase) == len(uppercase) == 1
        assert lowercase[0][0].content == uppercase[0][0].content == matching_content
        assert lowercase[0][0].id == uppercase[0][0].id
        assert lowercase[0][0].metadata["source"] == "keyword"
        assert lowercase[0][0].metadata["search_source"] == "keyword"
        assert lowercase[0][0].metadata["ts_rank_score"] > 0
        assert lowercase[0][0].metadata["fts_rank"] == pytest.approx(lowercase[0][0].metadata["ts_rank_score"])
        assert lowercase[0][1] == pytest.approx(lowercase[0][0].metadata["ts_rank_score"])
        assert lowercase[0][1] < 1.0
    finally:
        await _drop_test_table(database)


@pytest.mark.asyncio
async def test_keyword_search_applies_metadata_filters_before_limit() -> None:
    database = await _fresh_database()
    support_content = "Customer renewal playbook for the support organization."

    try:
        await _seed_documents(
            database,
            [
                Document(
                    id=str(uuid.uuid4()),
                    content="Customer renewal playbook for the sales organization.",
                    metadata={
                        "document_uuid": str(uuid.uuid4()),
                        "chunk_index": 0,
                        "department": "sales",
                    },
                ),
                Document(
                    id=str(uuid.uuid4()),
                    content=support_content,
                    metadata={
                        "document_uuid": str(uuid.uuid4()),
                        "chunk_index": 1,
                        "department": "support",
                    },
                ),
            ],
        )

        results = await database._keyword_search(
            "customer renewal playbook",
            top_k=1,
            metadata_filters={"department": "support"},
        )

        assert len(results) == 1
        assert results[0][0].content == support_content
        assert results[0][0].metadata["department"] == "support"
    finally:
        await _drop_test_table(database)


@pytest.mark.asyncio
async def test_keyword_search_conjoins_logical_and_field_sibling_filters() -> None:
    database = await _fresh_database()
    internal_content = "Customer renewal policy for internal support teams."

    try:
        await _seed_documents(
            database,
            [
                Document(
                    id=str(uuid.uuid4()),
                    content=internal_content,
                    metadata={
                        "document_uuid": str(uuid.uuid4()),
                        "chunk_index": 0,
                        "department": "support",
                        "visibility": "internal",
                    },
                ),
                Document(
                    id=str(uuid.uuid4()),
                    content="Customer renewal policy for public sales teams.",
                    metadata={
                        "document_uuid": str(uuid.uuid4()),
                        "chunk_index": 1,
                        "department": "sales",
                        "visibility": "public",
                    },
                ),
            ],
        )

        results = await database._keyword_search(
            "customer renewal policy",
            top_k=10,
            metadata_filters={
                "$or": [{"department": "support"}, {"department": "sales"}],
                "visibility": "internal",
            },
        )

        assert [result.content for result, _score in results] == [internal_content]
        assert results[0][0].metadata["visibility"] == "internal"
    finally:
        await _drop_test_table(database)


@pytest.mark.asyncio
async def test_keyword_search_preserves_direct_bounded_rank_and_sql_order() -> None:
    database = await _fresh_database()

    try:
        await _seed_documents(
            database,
            [
                Document(
                    id=str(uuid.uuid4()),
                    content="renewal renewal renewal renewal renewal policy",
                    metadata={"document_uuid": str(uuid.uuid4()), "chunk_index": 0},
                ),
                Document(
                    id=str(uuid.uuid4()),
                    content="renewal policy",
                    metadata={"document_uuid": str(uuid.uuid4()), "chunk_index": 1},
                ),
            ],
        )

        results = await database._keyword_search("renewal", top_k=10)
        scores = [score for _document, score in results]
        raw_scores = [document.metadata["ts_rank_score"] for document, _score in results]

        assert len(results) == 2
        assert 0 < scores[1] < scores[0] < 1.0
        assert raw_scores[0] > raw_scores[1] > 0
        assert scores == pytest.approx(raw_scores)
        assert [document.metadata["fts_rank"] for document, _score in results] == pytest.approx(scores)
    finally:
        await _drop_test_table(database)
