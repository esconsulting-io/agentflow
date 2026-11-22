"""No-op and rejected vector requests must not create pools or tables."""

import os
import uuid

import asyncpg
import pytest

from framework.knowledge.base import Document
from framework.knowledge.vectordb.pgvector_db import PGVectorDB, close_shared_pools

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("operation", ["empty_keyword", "invalid_neighbor", "invalid_document"])
async def test_vector_preflight_does_not_open_a_pool_or_mutate_schema(operation):
    dsn = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://")
    table = f"preflight_{uuid.uuid4().hex}"
    db = PGVectorDB(dsn=dsn, table_name=table, kb_id="preflight")
    control = await asyncpg.connect(dsn)
    try:
        if operation == "empty_keyword":
            assert await db._keyword_search("   ", 5) == []
        elif operation == "invalid_neighbor":
            assert await db.fetch_neighbors_by_chunk_id("no-index", 1) == []
        else:
            with pytest.raises(ValueError, match="s3_key must be a non-empty, trimmed string"):
                await db.add_document_chunks(
                    "invalid",
                    [Document(id="invalid", content="invalid", metadata={})],
                    [[1, 0, 0]],
                    file_hash="0" * 64,
                    s3_key=" ",
                    source_file="invalid.md",
                )
        assert db._pool is None
        assert await control.fetchval("SELECT to_regclass($1)", table) is None

        # The same instance must still acquire a healthy pool for real work.
        await db.add_document_chunks(
            "doc",
            [Document(id="valid", content="preflight example", metadata={"document_uuid": "doc"})],
            [[1, 0, 0]],
            file_hash="0" * 64,
            s3_key="knowledge_bases/preflight/doc.md",
            source_file="doc.md",
        )
        chunks = await db.fetch_document_chunks("doc")
        assert [(doc.id, doc.content) for doc in chunks] == [("preflight:doc:0", "preflight example")]
        assert [(doc.id, score > 0) for doc, score in await db._keyword_search("example", 5)] == [
            ("preflight:doc:0", True)
        ]
    finally:
        await close_shared_pools()
        await control.execute(f"DROP TABLE IF EXISTS {table}")
        await control.close()
