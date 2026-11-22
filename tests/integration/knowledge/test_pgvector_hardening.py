"""Tests for PR B KB hardening: chunk dedup on re-ingest + embedding-dim validation.

Covers:
- ``add_document_chunks`` rejects a batch with inconsistent embedding dims.
- ``_check_query_dim`` raises ``VectorDBError`` with actionable detail when a
  query embedding doesn't match the KB's stored dim; passes when they match.
- Re-ingesting the same ``document_id`` with fewer chunks removes the stale
  trailing chunks (the main regression we're protecting against). Gated on
  ``DATABASE_URL`` — skipped in envs without a local pgvector.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest

from framework.knowledge.base import Document
from framework.knowledge.exceptions import IndexingError, VectorDBError
from framework.knowledge.vectordb.pgvector_db import PGVectorDB

pytestmark = pytest.mark.usefixtures("requires_database")


@pytest.fixture
async def local_kb_storage(monkeypatch, cleanup_created_knowledge_bases):
    # These DB tests insert source-object keys but never upload objects. Keep
    # database cleanup real and model the empty external storage boundary.
    storage = SimpleNamespace(delete_kb_files=AsyncMock(return_value=0))
    monkeypatch.setattr("framework.services.s3_service.get_s3_service", lambda _tenant: storage)
    yield
    # Run while this boundary is installed; the global cleanup then has no rows.
    await cleanup_created_knowledge_bases()


class _DeterministicEmbedder:
    dimension = 1536

    async def initialize(self) -> None:
        return None

    def get_embedding_dimension(self) -> int:
        return self.dimension

    async def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return [self._embed(text) for text in texts]

    @classmethod
    def _embed(cls, text: str) -> list[float]:
        vector = [0.0] * cls.dimension
        for index, byte in enumerate(text.encode()):
            vector[index % cls.dimension] += float(byte)
        return vector


def _knowledge_base_with_local_embedder(*, name: str, description: str):
    from framework.knowledge.knowledge_base import KnowledgeBase

    kb = KnowledgeBase(
        name=name,
        description=description,
        source_paths=[],
        vector_db_type="pgvector",
    )
    kb._embedder = _DeterministicEmbedder()
    return kb


def _pg_available() -> bool:
    return bool(os.getenv("DATABASE_URL"))


@pytest.fixture
def fake_db() -> PGVectorDB:
    # Explicit DSN skips the tenant-context requirement; the pool is lazy
    # so no connection opens for pure-Python tests.
    return PGVectorDB(table_name="kb_documents", dsn="postgres://fake/db", kb_id="kb-unit")


class TestBatchDimValidation:
    @pytest.mark.asyncio
    async def test_mixed_dim_batch_rejected(self, fake_db: PGVectorDB):
        chunks = [
            Document(id="c0", content="first", metadata={"chunk_index": 0}),
            Document(id="c1", content="second", metadata={"chunk_index": 1}),
        ]
        embeddings = [[0.0] * 1536, [0.0] * 384]  # divergent dims

        with pytest.raises(IndexingError, match="Inconsistent embedding dimensions"):
            await fake_db.add_document_chunks(
                document_id="doc-mixed",
                chunks=chunks,
                embeddings=embeddings,
                file_hash="hash0",
                source_file="mixed.txt",
                s3_key="knowledge_bases/kb-unit/source.txt",
            )

    @pytest.mark.asyncio
    async def test_missing_source_file_rejected(self, fake_db: PGVectorDB):
        chunks = [Document(id="c0", content="x", metadata={"chunk_index": 0})]
        embeddings = [[0.0] * 384]

        with pytest.raises(ValueError, match="source_file is required"):
            await fake_db.add_document_chunks(
                document_id="doc-nosource",
                chunks=chunks,
                embeddings=embeddings,
                file_hash="hash0",
                source_file=None,
                s3_key="knowledge_bases/kb-unit/source.txt",
            )

    @pytest.mark.asyncio
    async def test_missing_document_id_rejected(self, fake_db: PGVectorDB):
        chunks = [Document(id="c0", content="x", metadata={"chunk_index": 0})]
        embeddings = [[0.0] * 384]

        with pytest.raises(ValueError, match="document_id is required"):
            await fake_db.add_document_chunks(
                document_id="",
                chunks=chunks,
                embeddings=embeddings,
                file_hash="hash0",
                source_file="ok.txt",
                s3_key="knowledge_bases/kb-unit/source.txt",
            )

    @pytest.mark.asyncio
    @pytest.mark.parametrize("s3_key", ["", " padded", "padded "])
    async def test_missing_or_padded_source_object_key_rejected(self, fake_db: PGVectorDB, s3_key: str):
        chunks = [Document(id="c0", content="x", metadata={"chunk_index": 0})]
        embeddings = [[0.0] * 384]

        with pytest.raises(ValueError, match="s3_key must be a non-empty, trimmed string"):
            await fake_db.add_document_chunks(
                document_id="doc-invalid-source-key",
                chunks=chunks,
                embeddings=embeddings,
                file_hash="hash0",
                source_file="ok.txt",
                s3_key=s3_key,
            )


class TestQueryDimValidation:
    @pytest.mark.asyncio
    async def test_matching_dim_is_noop(self, fake_db: PGVectorDB):
        fake_db._cached_kb_dim = 1536
        # No exception expected — 1536-dim query against 1536-dim KB.
        await fake_db._check_query_dim([0.0] * 1536)

    @pytest.mark.asyncio
    async def test_mismatched_dim_raises_with_actionable_detail(self, fake_db: PGVectorDB):
        fake_db._cached_kb_dim = 1536
        with pytest.raises(VectorDBError) as exc_info:
            await fake_db._check_query_dim([0.0] * 384)

        err = exc_info.value
        assert "dimension mismatch" in str(err).lower()
        assert "1536" in str(err) and "384" in str(err), (
            f"Error should name both the expected and actual dims; got: {err}"
        )
        assert err.details["expected_dim"] == 1536
        assert err.details["got_dim"] == 384
        assert err.details["kb_id"] == "kb-unit"
        # Dim mismatch is a configuration error — not retryable.
        assert err.retryable is False

    @pytest.mark.asyncio
    async def test_empty_query_embedding_is_noop(self, fake_db: PGVectorDB):
        fake_db._cached_kb_dim = 1536
        # No cached-dim lookup, no raise. A search with no query vector is
        # keyword-only and can't be a dim mismatch.
        await fake_db._check_query_dim([])

    @pytest.mark.asyncio
    @pytest.mark.database
    @pytest.mark.integration
    @pytest.mark.skipif(not _pg_available(), reason="DATABASE_URL required for cache-refresh regression")
    async def test_add_document_chunks_refreshes_cached_dim(self, local_kb_storage):
        """Re-ingest with a new embedder dim must refresh the cached dim.

        Regression for the scenario where an operator swaps a KB's embedding
        model between ingestions: the DB holds the new dim per-row (migration
        0026), but a stale ``_cached_kb_dim`` would keep raising
        ``VectorDBError`` on every subsequent search that correctly supplies
        the new dim. The fix at the end of ``add_document_chunks`` writes
        the batch's dim into the cache, overwriting any prior value.

        Uses the real KB stack because the cache-refresh hook runs at the
        tail of a full add-chunks call — mocking the DB path would test a
        shape we don't actually run. The "previous" dim is injected directly
        into the cache to simulate a prior search under the old model
        without needing a second embedder.
        """
        from framework.knowledge import kb_registry

        kb = _knowledge_base_with_local_embedder(
            name=f"test_cache_refresh_{uuid.uuid4().hex[:8]}",
            description="Cache-refresh regression",
        )
        await kb.save_to_database()
        await kb_registry.register(kb, auto_initialize=True)
        try:
            await kb.embedder.initialize()

            # Pretend a prior search under a now-replaced embedder cached a
            # mismatching dim. Without the fix, the cache would stay at this
            # value even after a re-ingest produces rows with a different dim.
            stale_dim = 9999
            kb.vector_db._cached_kb_dim = stale_dim

            doc = Document(id="seed", content="priming content", metadata={"chunk_index": 0})
            emb = await kb.embedder.embed_documents([doc.content])
            await kb.vector_db.add_document_chunks(
                document_id="prime_doc",
                chunks=[doc],
                embeddings=emb,
                file_hash="h1",
                source_file="prime.txt",
                s3_key=f"knowledge_bases/{kb.id}/source.txt",
            )
            expected_dim = len(emb[0])
            assert expected_dim != stale_dim, "precondition: embedder dim differs from injected stale dim"
            assert kb.vector_db._cached_kb_dim == expected_dim, (
                f"add_document_chunks must refresh the cache to the newly-written dim "
                f"(expected {expected_dim}, got {kb.vector_db._cached_kb_dim})"
            )
        finally:
            kb_registry.clear()

    @pytest.mark.asyncio
    async def test_no_cached_dim_skips_validation_for_empty_kb(self, monkeypatch, fake_db: PGVectorDB):
        """A freshly-created KB has no rows and no cached dim yet.

        ``_check_query_dim`` must not raise just because the cache is
        cold — it falls through silently and lets the subsequent insert or
        query validate the dim at the DB layer. We stub ``_ensure_pool``
        and the pool's ``acquire`` / ``fetchrow`` to simulate "no rows
        match" without opening a real connection.
        """

        class _FakeConn:
            async def fetchrow(self, *_args, **_kwargs):
                return None

        class _FakePoolCtx:
            async def __aenter__(self):
                return _FakeConn()

            async def __aexit__(self, *_a):
                return False

        class _FakePool:
            def acquire(self):
                return _FakePoolCtx()

        async def _noop_ensure_pool(self):
            self._pool = _FakePool()

        monkeypatch.setattr(PGVectorDB, "_ensure_pool", _noop_ensure_pool)

        await fake_db._check_query_dim([0.0] * 1536)
        assert fake_db._cached_kb_dim is None, "Cache should remain empty when DB has no rows"


@pytest.mark.asyncio
@pytest.mark.database
@pytest.mark.integration
@pytest.mark.skipif(
    not _pg_available(),
    reason="DATABASE_URL not configured; set DATABASE_URL to enable pgvector dedup test",
)
async def test_reingest_with_fewer_chunks_removes_stale_rows(local_kb_storage):
    """The regression we're protecting against.

    Ingest a document with 5 chunks. Re-ingest with 3 chunks (simulating a
    chunking-strategy change that produces larger chunks). The 2 trailing
    chunks from the first pass must be gone.
    """
    from framework.knowledge import kb_registry

    kb = _knowledge_base_with_local_embedder(
        name=f"test_dedup_{uuid.uuid4().hex[:8]}",
        description="Dedup regression test",
    )
    await kb.save_to_database()
    await kb_registry.register(kb, auto_initialize=True)
    try:
        await kb.embedder.initialize()

        # First pass: 5 chunks.
        first_chunks = [
            Document(id=f"c{i}", content=f"chunk number {i}", metadata={"chunk_index": i}) for i in range(5)
        ]
        first_embs = await kb.embedder.embed_documents([c.content for c in first_chunks])
        await kb.vector_db.add_document_chunks(
            document_id="regression_doc",
            chunks=first_chunks,
            embeddings=first_embs,
            file_hash="v1",
            source_file="regression.txt",
            s3_key=f"knowledge_bases/{kb.id}/source.txt",
        )
        first_count = await kb.vector_db.document_count()
        assert first_count >= 5

        # Second pass: 3 chunks for the same document_id (same source file,
        # different chunking). The 2 trailing chunks from the first pass
        # must be removed by the delete-then-insert contract.
        second_chunks = [
            Document(id=f"c{i}", content=f"chunk number {i} (rechunked)", metadata={"chunk_index": i}) for i in range(3)
        ]
        second_embs = await kb.embedder.embed_documents([c.content for c in second_chunks])
        await kb.vector_db.add_document_chunks(
            document_id="regression_doc",
            chunks=second_chunks,
            embeddings=second_embs,
            file_hash="v2",
            source_file="regression.txt",
            s3_key=f"knowledge_bases/{kb.id}/source.txt",
        )

        chunks_after = await kb.vector_db.fetch_document_chunks("regression_doc")
        assert len(chunks_after) == 3, (
            f"Expected only 3 chunks after re-ingest; found {len(chunks_after)}. "
            "Stale chunks from the first pass were not removed."
        )
        assert all("rechunked" in c.content for c in chunks_after), (
            "Post-reingest chunks should have the NEW content, not the stale v1 content"
        )
    finally:
        kb_registry.clear()
