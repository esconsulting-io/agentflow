"""Metadata samples retain typed values and enforce file/KB boundaries in one read."""

import asyncio
from contextlib import asynccontextmanager
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import asyncpg
import pytest

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.search_models import SearchParams
from framework.knowledge.search_orchestrator import SearchExecutor
from framework.knowledge.vectordb.pgvector_db import PGVectorDB

pytestmark = [pytest.mark.integration, pytest.mark.knowledge, pytest.mark.database]


@pytest.mark.asyncio
@pytest.mark.parametrize("count", [1, 1000])
@pytest.mark.parametrize("read_kind", ["metadata", "browse", "keyword", "semantic", "hybrid"])
async def test_metadata_sampling_excludes_denied_and_foreign_chunks_before_limit(count, read_kind, monkeypatch):
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        pytest.fail("DATABASE_URL is required for metadata sampling PostgreSQL tests")
    connection = await asyncpg.connect(dsn.replace("postgresql+asyncpg://", "postgresql://"))
    try:
        await connection.execute(
            "CREATE TEMP TABLE kb_documents (id text PRIMARY KEY, kb_id uuid, "
            "document_id text, source_file text, content text, chunk_metadata jsonb, "
            "chunk_index integer DEFAULT 0, s3_key text, "
            "embedding vector(1536) DEFAULT (ARRAY[0.9, 0.1] || array_fill(0::real, ARRAY[1534]))::vector, "
            "content_tsvector tsvector GENERATED ALWAYS AS (to_tsvector('english', content)) STORED)"
        )
        await connection.execute(
            "CREATE TEMP TABLE kb_source_files (kb_id uuid, document_id text, original_filename text)"
        )
        kb_id = str(uuid.uuid4())
        rows = [
            (
                str(uuid.UUID(int=i + 10)),
                kb_id,
                f"visible-{i}",
                f"source-{i}.pdf",
                "Equal text across sources",
                json.dumps({"approved": False, "amount": 0, "source_file": f"source-{i}.pdf"}),
            )
            for i in range(count)
        ]
        rows.extend(
            [
                (
                    str(uuid.UUID(int=1)),
                    kb_id,
                    "denied-doc",
                    "doc-denial.pdf",
                    "",
                    json.dumps({"secret": "doc", "approved": False, "amount": 0}),
                ),
                (
                    str(uuid.UUID(int=2)),
                    kb_id,
                    "denied-source",
                    "private.pdf",
                    "",
                    json.dumps({"secret": "source", "approved": False, "amount": 0}),
                ),
                (
                    str(uuid.UUID(int=3)),
                    kb_id,
                    "denied-filename",
                    "s3/other.pdf",
                    "",
                    json.dumps({"filename": "hidden.pdf", "secret": "filename", "approved": False, "amount": 0}),
                ),
                (
                    str(uuid.UUID(int=4)),
                    str(uuid.uuid4()),
                    "foreign",
                    "foreign.pdf",
                    "",
                    json.dumps({"secret": "foreign", "approved": False, "amount": 0}),
                ),
            ]
        )
        for index, metadata in enumerate(
            [{"original_filename": "original-hidden.pdf"}, {"file_name": "named-hidden.pdf"}, {}], start=5
        ):
            rows.append(
                (
                    str(uuid.UUID(int=index)),
                    kb_id,
                    f"inventory-{index}",
                    f"knowledge_bases/{kb_id}/{index}-hash.pdf",
                    "Equal text across sources",
                    json.dumps({**metadata, "secret": "original", "approved": False, "amount": 0}),
                )
            )
        await connection.execute(
            "INSERT INTO kb_source_files VALUES ($1,$2,$3)", kb_id, "inventory-7", "inventory-hidden.pdf"
        )
        # A same-ID source from another KB must not restrict the visible chunk.
        await connection.execute(
            "INSERT INTO kb_source_files VALUES ($1,$2,$3)", str(uuid.uuid4()), "visible-0", "inventory-hidden.pdf"
        )
        rows = [(a, b, c, d, "Equal text across sources", f) for a, b, c, d, _e, f in rows]
        await connection.executemany(
            "INSERT INTO kb_documents (id,kb_id,document_id,source_file,content,chunk_metadata) "
            "VALUES ($1,$2,$3,$4,$5,$6)",
            rows,
        )
        await connection.execute(
            "UPDATE kb_documents SET embedding = (ARRAY[1::real] || array_fill(0::real, ARRAY[1535]))::vector "
            "WHERE chunk_metadata ? 'secret'"
        )
        reads = []

        class CountedConnection:
            async def fetch(self, query, *params):
                reads.append(query)
                return await connection.fetch(query, *params)

            async def fetchval(self, query, *params):
                reads.append(query)
                return await connection.fetchval(query, *params)

            async def fetchrow(self, query, *params):
                reads.append(query)
                return await connection.fetchrow(query, *params)

            def transaction(self):
                return connection.transaction()

            async def execute(self, query, *params):
                return await connection.execute(query, *params)

        fixture_connection_lock = asyncio.Lock()

        @asynccontextmanager
        async def acquire():
            # Both hybrid branches use this one connection's temporary tables.
            async with fixture_connection_lock:
                yield CountedConnection()

        db = PGVectorDB(dsn=dsn, table_name="kb_documents", kb_id=kb_id)
        db._pool = SimpleNamespace(acquire=acquire)
        monkeypatch.setattr(db, "_ensure_pool", AsyncMock())
        kb = KnowledgeBase(name="Metadata sample", description="Public fixture")
        kb._id = kb_id
        kb._initialized = True
        kb._vector_db = db
        denied = [
            "denied-doc",
            "private.pdf",
            "hidden.pdf",
            "original-hidden.pdf",
            "named-hidden.pdf",
            "inventory-hidden.pdf",
        ]
        if read_kind == "metadata":
            docs = await kb.list_documents(
                limit=count,
                include_content=False,
                denied_resource_ids=denied,
                metadata_filters={"approved": False, "amount": 0},
            )
            assert len(reads) == 1
            assert all(doc.content == "" for doc in docs)
        elif read_kind == "browse":
            total, docs = await db.fetch_chunk_page(page=1, page_size=count, denied_resource_ids=denied)
            assert len(reads) == 2
            assert total == count
        else:
            request = SearchParams(
                query="Equal text",
                top_k=count,
                similarity_threshold=0.1,
                search_type=read_kind,
                denied_resource_ids=denied,
                metadata_filters={"approved": False, "amount": 0},
            )
            results = await SearchExecutor(kb)._execute_single_search(
                query=request.query,
                query_embedding=[1.0, 0.0, 0.0],
                top_k=count,
                search_type=request.search_type,
                request=request,
            )
            docs = [doc for doc, _score in results]
            assert len(reads) == {"keyword": 1, "semantic": 1, "hybrid": 2}[read_kind]
        assert len(docs) == count
        assert {doc.id for doc in docs} == {str(uuid.UUID(int=i + 10)) for i in range(count)}
        assert all(doc.metadata["approved"] is False and type(doc.metadata["amount"]) is int for doc in docs)
        assert all("secret" not in doc.metadata for doc in docs)
    finally:
        await connection.close()  # The connection owns and removes its temporary table.
