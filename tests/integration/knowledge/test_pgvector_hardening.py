"""Tests for KB hardening: chunk dedup on re-ingest + batch validation.

Covers:
- ``add_document_chunks`` rejects a batch with inconsistent embedding dims.
- Re-ingesting the same ``document_id`` with fewer chunks removes the stale
  trailing chunks (the main regression we're protecting against). Gated on
  ``DATABASE_URL`` — skipped in envs without a local pgvector.
"""

from __future__ import annotations

import os
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock
import uuid

import pytest

from framework.database.connection import resolved_tenant_name
from framework.knowledge.base import Document
from framework.knowledge.exceptions import IndexingError
from framework.knowledge.vectordb.pgvector_db import PGVectorDB
from tests.fixtures.knowledge_bases import make_knowledge_base
from tests.fixtures.vector_store import document_chunks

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

    kb = make_knowledge_base(
        name=name,
        description=description,
        tenant=cast(str, resolved_tenant_name()),
        source_paths=[],
    )
    kb._embedder = _DeterministicEmbedder()
    return kb


def _pg_available() -> bool:
    return bool(os.getenv("DATABASE_URL"))


@pytest.fixture
def fake_db() -> PGVectorDB:
    # Batch validation runs before any connection is borrowed.
    return PGVectorDB(kb_id="kb-unit")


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

        chunks_after = await document_chunks(kb.id, "regression_doc")
        assert len(chunks_after) == 3, (
            f"Expected only 3 chunks after re-ingest; found {len(chunks_after)}. "
            "Stale chunks from the first pass were not removed."
        )
        assert all("rechunked" in c.content for c in chunks_after), (
            "Post-reingest chunks should have the NEW content, not the stale v1 content"
        )
    finally:
        kb_registry.clear()
