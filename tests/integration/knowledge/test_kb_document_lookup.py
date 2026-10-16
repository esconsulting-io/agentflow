"""Integration coverage for ``lookup_kb_document_reference`` against a real PostgreSQL row."""

from __future__ import annotations

import os
import uuid

import pytest
import sqlalchemy as sa

from framework.knowledge.kb_document_lookup import lookup_kb_document_reference


def _pg_available() -> bool:
    return bool(os.getenv("DATABASE_URL"))


pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
    pytest.mark.skipif(
        not _pg_available(),
        reason="DATABASE_URL required for kb_documents lookup tests",
    ),
]


@pytest.fixture
async def seeded_kb_document():
    """Seed a knowledge_bases + kb_documents pair, yield the IDs, clean up after."""
    from framework.database.connection import get_database, set_current_tenant
    from framework.database.migration_models import KBDocumentModel, KnowledgeBaseModel

    set_current_tenant(os.environ["TENANT"])
    kb_uuid = uuid.uuid4()
    document_id = f"doc-{uuid.uuid4().hex[:8]}"
    chunk_id = f"chunk-{uuid.uuid4().hex[:8]}"
    source_file = "uploads/example.md"
    s3_key = f"knowledge_bases/{kb_uuid}/example.md"

    db = await get_database()
    async with db.async_session_factory() as session:
        session.add(
            KnowledgeBaseModel(
                id=kb_uuid,
                name=f"test_kb_lookup_{kb_uuid.hex[:8]}",
                description="kb_document_lookup unit fixture",
                config={"vector_db": {"type": "pgvector"}},
            )
        )
        session.add(
            KBDocumentModel(
                id=chunk_id,
                kb_id=kb_uuid,
                document_id=document_id,
                chunk_index=0,
                content="seeded content",
                chunk_metadata={"source_file": source_file},
                source_file=source_file,
                s3_key=s3_key,
            )
        )
        await session.commit()

    try:
        yield {
            "kb_id": str(kb_uuid),
            "document_id": document_id,
            "source_file": source_file,
            "s3_key": s3_key,
        }
    finally:
        async with db.async_session_factory() as session:
            await session.execute(sa.delete(KBDocumentModel).where(KBDocumentModel.kb_id == kb_uuid))
            await session.execute(sa.delete(KnowledgeBaseModel).where(KnowledgeBaseModel.id == kb_uuid))
            await session.commit()
        set_current_tenant(None)


async def test_lookup_returns_seeded_reference(seeded_kb_document):
    reference = await lookup_kb_document_reference(
        kb_id=seeded_kb_document["kb_id"],
        document_id=seeded_kb_document["document_id"],
        file_path=None,
    )
    assert reference == {
        "document_id": seeded_kb_document["document_id"],
        "file_path": seeded_kb_document["source_file"],
        "source_file": seeded_kb_document["source_file"],
        "s3_key": seeded_kb_document["s3_key"],
    }


async def test_lookup_returns_none_for_unknown_document(seeded_kb_document):
    reference = await lookup_kb_document_reference(
        kb_id=seeded_kb_document["kb_id"],
        document_id="does-not-exist",
        file_path=None,
    )
    assert reference is None


async def test_lookup_returns_none_when_document_id_missing(seeded_kb_document):
    reference = await lookup_kb_document_reference(
        kb_id=seeded_kb_document["kb_id"],
        document_id=None,
        file_path="uploads/example.md",
    )
    assert reference is None
