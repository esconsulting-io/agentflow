"""Exercise the fixed-width conversion against the real pgvector table and indexes."""

import importlib
from uuid import uuid4

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import get_async_session

pytestmark = [pytest.mark.integration, pytest.mark.database]


def _upgrade(connection: sa.Connection) -> None:
    migration = importlib.import_module("agentflow_core.migrations.versions.0522_normalize_kb_vector_width")
    with Operations.context(MigrationContext.configure(connection)):
        migration.upgrade()


async def test_preserves_narrow_vectors_nulls_and_indexes(processing_tenant):
    kb_id = uuid4()
    async with get_async_session() as session:
        # Keep the simulated legacy schema and data inside a rollback-only transaction.
        try:
            await session.execute(sa.text("TRUNCATE public.kb_documents"))
            await session.execute(sa.text("ALTER TABLE public.kb_documents ALTER COLUMN embedding TYPE vector(1024)"))
            await session.execute(
                sa.text("INSERT INTO knowledge_bases (id, name, config) VALUES (:id, 'Width fixture', '{}')"),
                {"id": kb_id},
            )
            await session.execute(
                sa.text("""
                    INSERT INTO kb_documents
                        (id, kb_id, document_id, chunk_index, content, source_file, s3_key, embedding_model, embedding)
                    VALUES
                        ('narrow', :kb, 'doc', 0, 'sample', 'sample.txt', 'sample.txt', 'fixture',
                         (ARRAY[0.25::real] || array_fill(0::real, ARRAY[1022]) || ARRAY[-0.5::real])::vector),
                        ('empty', :kb, 'doc', 1, 'sample', 'sample.txt', 'sample.txt', 'fixture', NULL)
                """),
                {"kb": kb_id},
            )
            connection = await session.connection()
            await connection.run_sync(_upgrade)
            await connection.run_sync(_upgrade)
            rows = (await session.execute(sa.text("SELECT id, embedding::real[] FROM kb_documents"))).all()
            assert dict(rows) == {"narrow": [0.25, *([0.0] * 1022), -0.5, *([0.0] * 512)], "empty": None}
            assert await session.scalar(
                sa.text("""
                SELECT count(*) = 4 AND bool_and(i.indisvalid)
                FROM pg_index i JOIN pg_class c ON c.oid = i.indexrelid
                JOIN pg_am a ON a.oid = c.relam
                WHERE i.indrelid = 'public.kb_documents'::regclass AND a.amname = 'hnsw'
            """)
            )
        finally:
            await session.rollback()
