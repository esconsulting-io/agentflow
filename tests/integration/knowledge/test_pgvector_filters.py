"""Deterministic PostgreSQL coverage for semantic-search metadata filters."""

from __future__ import annotations

import math
import uuid

import pytest

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.knowledge.base import Document
from agentflow_core.knowledge.vectordb.pgvector_db import PGVectorDB
from tests.fixtures.vector_store import new_knowledge_base_id, ranked_chunks

pytestmark = [pytest.mark.integration, pytest.mark.database]

_EMBEDDING_DIM = 16


def _unit_vector(seed: int) -> list[float]:
    vector = [math.sin(seed * 12.9898 + index * 78.233) for index in range(_EMBEDDING_DIM)]
    norm = math.sqrt(sum(value * value for value in vector)) or 1.0
    return [value / norm for value in vector]


async def _fresh_database(tenant: str) -> PGVectorDB:
    return PGVectorDB(
        embedding_model=DEFAULT_EMBEDDING_MODEL, kb_id=await new_knowledge_base_id(tenant, name="semantic-filters")
    )


async def test_semantic_search_applies_json_dsl_filters_before_ranking(processing_tenant) -> None:
    database = await _fresh_database(processing_tenant)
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

    await database.add_document_chunks(
        document_id=str(uuid.uuid4()),
        chunks=documents,
        embeddings=[_unit_vector(index + 1) for index in range(len(documents))],
        file_hash=uuid.uuid4().hex,
        source_file="filter-fixture.txt",
        s3_key=f"knowledge_bases/{database.kb_id}/filter-fixture.txt",
    )

    date_filtered = await ranked_chunks(
        database,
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

    sibling_filtered = await ranked_chunks(
        database,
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

    source_filtered = await ranked_chunks(
        database,
        query_embedding=_unit_vector(12),
        top_k=5,
        threshold=-1.0,
        query="financial",
        search_type="semantic",
        metadata_filters={"source_file": "filter-fixture.txt"},
    )
    assert {document.content for document, _score in source_filtered} == {document.content for document in documents}


async def test_keyword_search_accepts_punctuation_in_metadata_keys(processing_tenant) -> None:
    database = await _fresh_database(processing_tenant)
    document = Document(
        id=str(uuid.uuid4()),
        content="Hyphenated team metadata handbook",
        metadata={"team-name": "platform"},
    )

    await database.add_document_chunks(
        document_id=str(uuid.uuid4()),
        chunks=[document],
        embeddings=[_unit_vector(30)],
        file_hash=uuid.uuid4().hex,
        source_file="punctuated-metadata-fixture.txt",
        s3_key=f"knowledge_bases/{database.kb_id}/punctuated-metadata-fixture.txt",
    )

    results = await ranked_chunks(
        database,
        query_embedding=_unit_vector(31),
        top_k=5,
        threshold=-1.0,
        query="hyphenated metadata",
        search_type="keyword",
        metadata_filters={"team-name": "platform"},
    )

    assert [result.content for result, _score in results] == [document.content]


async def test_semantic_search_filters_flat_metadata_and_reads_custom_as_an_ordinary_key(processing_tenant) -> None:
    database = await _fresh_database(processing_tenant)
    platform_content = "Platform engineering handbook"
    sales_content = "Sales enablement handbook"
    unlabeled_content = "General operations handbook"
    nested_content = "Nested metadata handbook"

    await database.add_document_chunks(
        document_id=str(uuid.uuid4()),
        chunks=[
            Document(
                id=str(uuid.uuid4()),
                content=platform_content,
                metadata={"team": "platform"},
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
                content=nested_content,
                metadata={"custom": {"team": "platform"}},
            ),
        ],
        embeddings=[_unit_vector(20), _unit_vector(21), _unit_vector(22), _unit_vector(23)],
        file_hash=uuid.uuid4().hex,
        source_file="custom-metadata-fixture.txt",
        s3_key=f"knowledge_bases/{database.kb_id}/custom-metadata-fixture.txt",
    )

    results = await ranked_chunks(
        database,
        query_embedding=_unit_vector(20),
        top_k=5,
        threshold=-1.0,
        query="engineering handbook",
        search_type="semantic",
        metadata_filters={"team": "platform"},
    )

    assert [document.content for document, _score in results] == [platform_content]
    assert results[0][0].metadata["team"] == "platform"

    existing = await ranked_chunks(
        database,
        query_embedding=_unit_vector(20),
        top_k=5,
        threshold=-1.0,
        query="handbook",
        search_type="semantic",
        metadata_filters={"team": {"$exists": True}},
    )
    assert {document.content for document, _score in existing} == {platform_content, sales_content}

    missing = await ranked_chunks(
        database,
        query_embedding=_unit_vector(20),
        top_k=5,
        threshold=-1.0,
        query="handbook",
        search_type="semantic",
        metadata_filters={"team": {"$exists": False}},
    )
    assert {document.content for document, _score in missing} == {unlabeled_content, nested_content}

    negated_existing = await ranked_chunks(
        database,
        query_embedding=_unit_vector(20),
        top_k=5,
        threshold=-1.0,
        query="handbook",
        search_type="semantic",
        metadata_filters={"$not": {"team": {"$exists": True}}},
    )
    assert {document.content for document, _score in negated_existing} == {unlabeled_content, nested_content}

    nested = await ranked_chunks(
        database,
        query_embedding=_unit_vector(20),
        top_k=5,
        threshold=-1.0,
        query="handbook",
        search_type="semantic",
        metadata_filters={"custom": {"$exists": True}},
    )
    assert [(document.content, document.metadata["custom"]) for document, _score in nested] == [
        (nested_content, {"team": "platform"})
    ]


async def test_custom_metadata_values_never_project_nested_keys(processing_tenant) -> None:
    database = await _fresh_database(processing_tenant)
    array_content = "Array custom metadata handbook"
    scalar_content = "Scalar custom metadata handbook"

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

    existing = await ranked_chunks(
        database,
        query_embedding=_unit_vector(40),
        top_k=5,
        threshold=-1.0,
        query="custom metadata handbook",
        search_type="semantic",
        metadata_filters={"team": {"$exists": True}},
    )
    missing = await ranked_chunks(
        database,
        query_embedding=_unit_vector(40),
        top_k=5,
        threshold=-1.0,
        query="custom metadata handbook",
        search_type="semantic",
        metadata_filters={"team": {"$exists": False}},
    )

    assert existing == []
    assert {document.content for document, _score in missing} == {array_content, scalar_content}


async def test_filters_preserve_scalar_types_and_bind_arbitrary_keys(processing_tenant) -> None:
    database = await _fresh_database(processing_tenant)
    injected_key = "x') OR TRUE --"
    documents = [
        Document(
            id=str(uuid.uuid4()),
            content="Numeric operations handbook",
            metadata={"amount": 10, "approved": False, injected_key: "match"},
        ),
        Document(
            id=str(uuid.uuid4()),
            content="Lower amount handbook",
            metadata={"amount": 2, "approved": True, injected_key: "other"},
        ),
        Document(
            id=str(uuid.uuid4()),
            content="String operations handbook",
            metadata={"amount": "10", "approved": "false"},
        ),
    ]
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
        results = await ranked_chunks(
            database,
            query_embedding=_unit_vector(60),
            top_k=5,
            threshold=-1.0,
            query="operations handbook",
            search_type="semantic",
            metadata_filters=filters,
        )
        assert [document.content for document, _score in results] == expected
