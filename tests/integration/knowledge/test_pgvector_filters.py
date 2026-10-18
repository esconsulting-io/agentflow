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

        source_filtered = await database.search(
            query_embedding=_unit_vector(12),
            top_k=5,
            threshold=-1.0,
            query="financial",
            search_type="semantic",
            metadata_filters={"source_file": "filter-fixture.txt"},
        )
        assert {document.content for document, _score in source_filtered} == {
            document.content for document in documents
        }
    finally:
        await _drop_test_table(database)


@pytest.mark.asyncio
async def test_keyword_search_accepts_punctuation_in_custom_metadata_keys() -> None:
    database = await _fresh_database()
    document = Document(
        id=str(uuid.uuid4()),
        content="Hyphenated team metadata handbook",
        metadata={"custom": {"team-name": "platform"}},
    )

    try:
        await database.add_document_chunks(
            document_id=str(uuid.uuid4()),
            chunks=[document],
            embeddings=[_unit_vector(30)],
            file_hash=uuid.uuid4().hex,
            source_file="punctuated-metadata-fixture.txt",
            s3_key=f"knowledge_bases/{database.kb_id}/punctuated-metadata-fixture.txt",
        )

        results = await database.search(
            query_embedding=_unit_vector(31),
            top_k=5,
            threshold=-1.0,
            query="hyphenated metadata",
            search_type="keyword",
            metadata_filters={"team-name": "platform"},
        )

        assert [result.content for result, _score in results] == [document.content]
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

        negated_existing = await database.search(
            query_embedding=_unit_vector(20),
            top_k=5,
            threshold=-1.0,
            query="handbook",
            search_type="semantic",
            metadata_filters={"$not": {"team": {"$exists": True}}},
        )
        assert [document.content for document, _score in negated_existing] == [unlabeled_content]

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


@pytest.mark.asyncio
async def test_exists_ignores_non_object_custom_metadata() -> None:
    database = await _fresh_database()
    array_content = "Array custom metadata handbook"
    scalar_content = "Scalar custom metadata handbook"

    try:
        await database.add_document_chunks(
            document_id=str(uuid.uuid4()),
            chunks=[
                Document(
                    id=str(uuid.uuid4()),
                    content=array_content,
                    metadata={"custom": ["team"]},
                ),
                Document(
                    id=str(uuid.uuid4()),
                    content=scalar_content,
                    metadata={"custom": "team"},
                ),
            ],
            embeddings=[_unit_vector(40), _unit_vector(41)],
            file_hash=uuid.uuid4().hex,
            source_file="non-object-custom-fixture.txt",
            s3_key=f"knowledge_bases/{database.kb_id}/non-object-custom-fixture.txt",
        )

        existing = await database.search(
            query_embedding=_unit_vector(40),
            top_k=5,
            threshold=-1.0,
            query="custom metadata handbook",
            search_type="semantic",
            metadata_filters={"team": {"$exists": True}},
        )
        missing = await database.search(
            query_embedding=_unit_vector(40),
            top_k=5,
            threshold=-1.0,
            query="custom metadata handbook",
            search_type="semantic",
            metadata_filters={"team": {"$exists": False}},
        )

        assert existing == []
        assert {document.content for document, _score in missing} == {array_content, scalar_content}
    finally:
        await _drop_test_table(database)


@pytest.mark.asyncio
@pytest.mark.parametrize("kb_id_type", ["text", "uuid"])
async def test_list_documents_sorts_custom_and_authoritative_metadata(kb_id_type) -> None:
    database = await _fresh_database()
    if kb_id_type == "uuid":
        async with database._pool.acquire() as connection:
            await connection.execute(
                f"ALTER TABLE {database.table_name} ALTER COLUMN kb_id TYPE uuid USING kb_id::uuid"
            )
    first_document = Document(
        id=str(uuid.uuid4()),
        content="Zulu custom metadata handbook",
        metadata={"custom": {"team-name": "zulu"}},
    )
    second_document = Document(
        id=str(uuid.uuid4()),
        content="Alpha custom metadata handbook",
        metadata={"custom": {"team-name": "alpha"}},
    )

    try:
        await database.add_document_chunks(
            document_id=str(uuid.uuid4()),
            chunks=[first_document],
            embeddings=[_unit_vector(50)],
            file_hash=uuid.uuid4().hex,
            source_file="zulu.txt",
            s3_key=f"knowledge_bases/{database.kb_id}/zulu.txt",
        )
        await database.add_document_chunks(
            document_id=str(uuid.uuid4()),
            chunks=[second_document],
            embeddings=[_unit_vector(51)],
            file_hash=uuid.uuid4().hex,
            source_file="alpha.txt",
            s3_key=f"knowledge_bases/{database.kb_id}/alpha.txt",
        )

        kb = KnowledgeBase(name="sort metadata", description="test", source_paths=[])
        kb._id = database.kb_id
        kb._initialized = True
        kb._vector_db = database

        by_team = await kb.list_documents(sort_by="team-name", include_content=False)
        by_source = await kb.list_documents(sort_by="source_file", include_content=False)

        assert [document.metadata["team-name"] for document in by_team] == ["alpha", "zulu"]
        assert [document.metadata["source_file"] for document in by_source] == ["alpha.txt", "zulu.txt"]
    finally:
        await _drop_test_table(database)


@pytest.mark.asyncio
async def test_nested_custom_filters_preserve_scalar_types_and_bind_arbitrary_keys() -> None:
    database = await _fresh_database()
    injected_key = "x') OR TRUE --"
    documents = [
        Document(
            id=str(uuid.uuid4()),
            content="Numeric operations handbook",
            metadata={"custom": {"amount": 10, "approved": False, injected_key: "match"}},
        ),
        Document(
            id=str(uuid.uuid4()),
            content="Lower amount handbook",
            metadata={"amount": 2, "approved": True, injected_key: "other"},
        ),
        Document(
            id=str(uuid.uuid4()),
            content="String operations handbook",
            metadata={"custom": {"amount": "10", "approved": "false"}},
        ),
    ]
    try:
        await database.add_document_chunks(
            document_id=str(uuid.uuid4()),
            chunks=documents,
            embeddings=[_unit_vector(60 + index) for index in range(len(documents))],
            file_hash=uuid.uuid4().hex,
            source_file="typed-custom.txt",
            s3_key=f"knowledge_bases/{database.kb_id}/typed-custom.txt",
        )
        for filters, expected in [
            ({"amount": {"$gt": 2}}, [documents[0].content]),
            ({"approved": False}, [documents[0].content]),
            ({"amount": "10"}, [documents[2].content]),
            ({injected_key: "match"}, [documents[0].content]),
            ({"$not": {injected_key: {"$exists": True}}}, [documents[2].content]),
        ]:
            results = await database.search(
                query_embedding=_unit_vector(60),
                top_k=5,
                threshold=-1.0,
                query="operations handbook",
                search_type="semantic",
                metadata_filters=filters,
            )
            assert [document.content for document, _score in results] == expected
    finally:
        await _drop_test_table(database)
