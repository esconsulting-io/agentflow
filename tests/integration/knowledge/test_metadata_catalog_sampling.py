"""Metadata samples retain typed values and enforce file/KB boundaries in one read."""

import asyncio
from contextlib import asynccontextmanager
import json
import os
import uuid

import asyncpg
import pytest

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.knowledge.vectordb import pgvector_db
from agentflow_core.knowledge.vectordb.pgvector_db import PGVectorDB
from agentflow_core.knowledge.vectordb.reads import sample_chunk_metadata

pytestmark = [pytest.mark.integration, pytest.mark.database]


@pytest.mark.parametrize("count", [1, 1000])
@pytest.mark.parametrize("read_kind", ["metadata", "browse", "keyword", "semantic", "hybrid"])
async def test_metadata_sampling_excludes_denied_and_foreign_chunks_before_limit(count, read_kind, monkeypatch):
    dsn = os.environ.get("DATABASE_URL")
    if not dsn:
        pytest.fail("DATABASE_URL is required for metadata sampling PostgreSQL tests")
    connection = await asyncpg.connect(dsn.replace("postgresql+asyncpg://", "postgresql://"))
    # Tenant connections decode jsonb to Python values and take JSON text for jsonb parameters.
    await connection.set_type_codec("jsonb", encoder=str, decoder=json.loads, schema="pg_catalog")
    try:
        await connection.execute(
            "CREATE TEMP TABLE kb_documents (id text PRIMARY KEY, kb_id uuid, "
            "document_id text, source_file text, content text, chunk_metadata jsonb, "
            "chunk_index integer DEFAULT 0, s3_key text, text_search_config regconfig DEFAULT 'english', "
            "embedding vector(1536) DEFAULT (ARRAY[0.9, 0.1] || array_fill(0::real, ARRAY[1534]))::vector, "
            "embedding_model text DEFAULT 'test-model', "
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
            """Counts chunk-table reads; the per-tenant pgvector version check is not one."""

            def _count(self, query):
                if "kb_documents" in query:
                    reads.append(query)

            async def fetch(self, query, *params):
                self._count(query)
                return await connection.fetch(query, *params)

            async def fetchval(self, query, *params):
                self._count(query)
                return await connection.fetchval(query, *params)

            async def fetchrow(self, query, *params):
                self._count(query)
                return await connection.fetchrow(query, *params)

            def transaction(self):
                return connection.transaction()

            def is_in_transaction(self):
                return connection.is_in_transaction()

            async def execute(self, query, *params):
                return await connection.execute(query, *params)

        fixture_connection_lock = asyncio.Lock()

        @asynccontextmanager
        async def acquire():
            # Both hybrid branches use this one connection's temporary tables.
            async with fixture_connection_lock:
                yield CountedConnection()

        monkeypatch.setattr(pgvector_db, "tenant_asyncpg_connection", acquire)
        db = PGVectorDB(embedding_model=DEFAULT_EMBEDDING_MODEL, kb_id=kb_id)
        denied = [
            "denied-doc",
            "private.pdf",
            "hidden.pdf",
            "original-hidden.pdf",
            "named-hidden.pdf",
            "inventory-hidden.pdf",
        ]
        if read_kind == "metadata":
            samples = await sample_chunk_metadata(
                CountedConnection(), kb_ids=[kb_id], denied_resource_ids=denied, sample_size=count
            )
            assert len(reads) == 1
            metadata = samples[kb_id]
            assert len(metadata) == count
            assert {item["document_id"] for item in metadata} == {f"visible-{i}" for i in range(count)}
            assert all(item["approved"] is False and type(item["amount"]) is int for item in metadata)
            assert all("secret" not in item for item in metadata)
            return
        if read_kind == "browse":
            total, docs = await db.fetch_chunk_page(limit=count, denied_resource_ids=denied)
            assert len(reads) == 2
            assert total == count
            # Anchored pages walk every visible chunk exactly once, in the single-page SQL order.
            expected = [doc.id for doc in docs]
            assert sorted(expected) == sorted(str(uuid.UUID(int=i + 10)) for i in range(count))
            walked: list[str] = []
            anchor = None
            while True:
                reads.clear()
                page_total, page = await db.fetch_chunk_page(
                    limit=400, after_chunk_id=anchor, denied_resource_ids=denied
                )
                assert len(reads) == 2 and page_total == count
                walked.extend(doc.id for doc in page)
                if len(page) < 400:
                    break
                anchor = page[-1].id
            assert walked == expected
        else:
            ranked_lists = await pgvector_db.search_chunks(
                [
                    pgvector_db.ChunkSearchTarget(
                        kb_id=kb_id,
                        embedding_space="test-model",
                        query_embeddings=([1.0, 0.0, 0.0],),
                        vector_fields=(),
                        title_alpha=0.0,
                        field_alphas={},
                        denied_resource_ids=tuple(denied),
                    )
                ],
                queries=["Equal text"],
                search_type=read_kind,
                alpha=0.5,
                limit=count,
                threshold=0.1,
                metadata_filters={"approved": False, "amount": 0},
            )
            assert len(reads) == 1
            for _branch, results in ranked_lists:
                docs = [doc for doc, _score in results][:count]
                assert len(docs) == count
                assert {doc.id for doc in docs} == {str(uuid.UUID(int=i + 10)) for i in range(count)}
        assert len(docs) == count
        assert {doc.id for doc in docs} == {str(uuid.UUID(int=i + 10)) for i in range(count)}
        assert all(doc.metadata["approved"] is False and type(doc.metadata["amount"]) is int for doc in docs)
        assert all("secret" not in doc.metadata for doc in docs)
    finally:
        await connection.close()  # The connection owns and removes its temporary table.
