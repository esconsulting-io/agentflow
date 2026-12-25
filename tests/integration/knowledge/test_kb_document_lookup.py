"""Integration coverage for ``lookup_kb_document_reference`` against a real PostgreSQL row."""

from __future__ import annotations

import json
import os
import uuid

import pytest
import sqlalchemy as sa

from agentflow_core.config.settings import DEFAULT_EMBEDDING_MODEL
from agentflow_core.knowledge.kb_document_lookup import lookup_kb_document_reference
from tests.fixtures.knowledge_bases import stored_config

pytestmark = [
    pytest.mark.integration,
    pytest.mark.asyncio,
]


@pytest.fixture
async def seeded_kb_document():
    """Seed a knowledge_bases + kb_documents pair, yield the IDs, clean up after."""
    from agentflow_core.database.connection import get_database, set_current_tenant
    from agentflow_core.database.migration_models import KBDocumentModel, KnowledgeBaseModel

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
                config=stored_config(),
            )
        )
        session.add(
            KBDocumentModel(
                embedding_model=DEFAULT_EMBEDDING_MODEL,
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
    # Exercise website metadata through actual aggregation rather than a fake
    # result row that only checked the SQL's spelling.
    from agentflow_core.database.connection import get_async_session

    async with get_async_session() as session:
        await session.execute(
            sa.text(
                "UPDATE kb_documents SET chunk_metadata=CAST(:metadata AS jsonb) "
                "WHERE kb_id=:kb_id AND document_id=:document_id"
            ),
            {
                "kb_id": seeded_kb_document["kb_id"],
                "document_id": seeded_kb_document["document_id"],
                "metadata": '{"source_type":"website","file_name":"Original Report.md"}',
            },
        )
        await session.commit()
    website_reference = await lookup_kb_document_reference(
        kb_id=seeded_kb_document["kb_id"], document_id=seeded_kb_document["document_id"], file_path=None
    )
    assert website_reference == reference | {"source_type": "website", "file_name": "Original Report.md"}


async def test_lookup_returns_none_for_unknown_document(seeded_kb_document):
    reference = await lookup_kb_document_reference(
        kb_id=seeded_kb_document["kb_id"],
        document_id="does-not-exist",
        file_path=None,
    )
    assert reference is None


@pytest.mark.parametrize("names", [("first.md", "second.md"), (42, 42)])
async def test_invalid_source_names_do_not_select_an_arbitrary_citation_file(seeded_kb_document, names):
    from agentflow_core.database.connection import get_async_session
    from agentflow_core.database.migration_models import KBDocumentModel
    from agentflow_core.knowledge.kb_source_objects import KBSourceObjectIntegrityError

    fixture = seeded_kb_document
    async with get_async_session() as session:
        await session.execute(
            sa.text(
                "UPDATE kb_documents SET chunk_metadata=CAST(:metadata AS jsonb) "
                "WHERE kb_id=:kb_id AND document_id=:document_id"
            ),
            {
                "kb_id": fixture["kb_id"],
                "document_id": fixture["document_id"],
                "metadata": json.dumps({"file_name": names[0]}),
            },
        )
        session.add(
            KBDocumentModel(
                embedding_model=DEFAULT_EMBEDDING_MODEL,
                id=uuid.uuid4().hex,
                kb_id=uuid.UUID(fixture["kb_id"]),
                document_id=fixture["document_id"],
                chunk_index=1,
                content="Second chunk",
                source_file=fixture["source_file"],
                s3_key=fixture["s3_key"],
                chunk_metadata={"file_name": names[1]},
            )
        )
        await session.commit()
    with pytest.raises(KBSourceObjectIntegrityError):
        await lookup_kb_document_reference(kb_id=fixture["kb_id"], document_id=fixture["document_id"], file_path=None)
    assert (
        await lookup_kb_document_reference(
            kb_id=fixture["kb_id"],
            document_id=fixture["document_id"],
            file_path=None,
            source_is_readable=lambda _id, _file: False,
        )
        is None
    )


async def test_lookup_returns_none_when_document_id_missing(seeded_kb_document):
    reference = await lookup_kb_document_reference(
        kb_id=seeded_kb_document["kb_id"],
        document_id=None,
        file_path="uploads/example.md",
    )
    assert reference is None
