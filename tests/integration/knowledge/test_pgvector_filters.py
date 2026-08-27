"""Deterministic PostgreSQL coverage for semantic-search metadata filters."""

from __future__ import annotations

import math
import os
import uuid

import pytest

from framework.knowledge.base import Document
from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.vectordb.pgvector_db import PGVectorDB

pytestmark = [pytest.mark.integration, pytest.mark.knowledge, pytest.mark.database]

_EMBEDDING_DIM = 16


def _required_database_url() -> str:
    database_url = os.getenv("DATABASE_URL")
    if not database_url:
        pytest.fail("DATABASE_URL is required for PGVector metadata-filter integration tests")
    return database_url.replace("postgresql+asyncpg://", "postgresql://")


def _unit_vector(seed: int) -> list[float]:
    vector = [math.sin(seed * 12.9898 + index * 78.233) for index in range(_EMBEDDING_DIM)]
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


async def _fresh_database() -> PGVectorDB:
    database = PGVectorDB(
        dsn=_required_database_url(),
        table_name=f"test_semantic_filters_{uuid.uuid4().hex[:12]}",
        kb_id=str(uuid.uuid4()),
        embedding_dim=_EMBEDDING_DIM,
    )
    await database._bootstrap()
    return database


async def _drop_test_table(database: PGVectorDB) -> None:
    await database._ensure_pool()
    async with database._pool.acquire() as connection:
        await connection.execute(f"DROP TABLE IF EXISTS {database.table_name}")
    await database.close()


@pytest.mark.asyncio
async def test_semantic_search_applies_json_dsl_filters_before_ranking() -> None:
    database = await _fresh_database()
    documents = [
        Document(
            id=str(uuid.uuid4()),
            content="Q1 2023 financial report revenue up",
            metadata={"category": "finance", "created_date": "2023-03-31", "region": "US"},
        ),
        Document(
            id=str(uuid.uuid4()),
            content="Q2 2024 financial outlook guidance",
            metadata={"category": "finance", "created_date": "2024-06-30", "region": "EU"},
        ),
        Document(
            id=str(uuid.uuid4()),
            content="Product roadmap artificial intelligence features",
            metadata={"category": "product", "created_date": "2024-02-01", "region": "US"},
        ),
    ]

    try:
        await database.add_document_chunks(
            document_id=str(uuid.uuid4()),
            chunks=documents,
            embeddings=[_unit_vector(index + 1) for index in range(len(documents))],
            file_hash=uuid.uuid4().hex,
            source_file="filter-fixture.txt",
            s3_key=f"knowledge_bases/{database.kb_id}/filter-fixture.txt",
        )

        date_filtered = await database.search(
            query_embedding=_unit_vector(10),
            top_k=5,
            threshold=-1.0,
            query="financial report",
            search_type="semantic",
            metadata_filters={
                "$and": [
                    {"category": "finance"},
                    {"created_date": {"$gte": "2023-01-01", "$lte": "2023-12-31"}},
                ]
            },
        )
        assert [document.content for document, _score in date_filtered] == [documents[0].content]

        sibling_filtered = await database.search(
            query_embedding=_unit_vector(11),
            top_k=5,
            threshold=-1.0,
            query="financial",
            search_type="semantic",
            metadata_filters={
                "$or": [{"category": "finance"}, {"category": "product"}],
                "region": "EU",
            },
        )
        assert [document.content for document, _score in sibling_filtered] == [documents[1].content]
    finally:
        await _drop_test_table(database)


@pytest.mark.asyncio
async def test_semantic_search_filters_legacy_nested_custom_metadata() -> None:
    database = await _fresh_database()
    platform_content = "Platform engineering handbook"
    sales_content = "Sales enablement handbook"
    unlabeled_content = "General operations handbook"
    conflicting_content = "Conflicting metadata handbook"

    try:
        await database.add_document_chunks(
            document_id=str(uuid.uuid4()),
            chunks=[
                Document(
                    id=str(uuid.uuid4()),
                    content=platform_content,
                    metadata={"custom": {"team": "platform"}},
                ),
                Document(
                    id=str(uuid.uuid4()),
                    content=sales_content,
                    metadata={"team": "sales"},
                ),
                Document(
                    id=str(uuid.uuid4()),
                    content=unlabeled_content,
                    metadata={"category": "operations"},
                ),
                Document(
                    id=str(uuid.uuid4()),
                    content=conflicting_content,
                    metadata={"team": "direct", "custom": {"team": None}},
                ),
            ],
            embeddings=[_unit_vector(20), _unit_vector(21), _unit_vector(22), _unit_vector(23)],
            file_hash=uuid.uuid4().hex,
            source_file="custom-metadata-fixture.txt",
            s3_key=f"knowledge_bases/{database.kb_id}/custom-metadata-fixture.txt",
        )

        results = await database.search(
            query_embedding=_unit_vector(20),
            top_k=5,
            threshold=-1.0,
            query="engineering handbook",
            search_type="semantic",
            metadata_filters={"team": "platform"},
        )

        assert [document.content for document, _score in results] == [platform_content]
        assert results[0][0].metadata["team"] == "platform"
        assert "custom" not in results[0][0].metadata

        existing = await database.search(
            query_embedding=_unit_vector(20),
            top_k=5,
            threshold=-1.0,
            query="handbook",
            search_type="semantic",
            metadata_filters={"team": {"$exists": True}},
        )
        assert {document.content for document, _score in existing} == {
            platform_content,
            sales_content,
            conflicting_content,
        }

        missing = await database.search(
            query_embedding=_unit_vector(20),
            top_k=5,
            threshold=-1.0,
            query="handbook",
            search_type="semantic",
            metadata_filters={"team": {"$exists": False}},
        )
        assert [document.content for document, _score in missing] == [unlabeled_content]

        conflicting = await database.search(
            query_embedding=_unit_vector(20),
            top_k=5,
            threshold=-1.0,
            query="handbook",
            search_type="semantic",
            metadata_filters={"team": "direct"},
        )
        assert [document.content for document, _score in conflicting] == []

        kb = KnowledgeBase(name="legacy metadata", description="test", source_paths=[])
        kb._id = database.kb_id
        kb._initialized = True
        kb._vector_db = database
        listed = await kb.list_documents(metadata_filters={"team": "platform"}, include_content=False)

        assert [document.id for document in listed] == [results[0][0].id]
        assert listed[0].metadata["team"] == "platform"
        assert "custom" not in listed[0].metadata
    finally:
        await _drop_test_table(database)
