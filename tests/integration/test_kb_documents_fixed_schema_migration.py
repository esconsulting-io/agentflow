"""Real PostgreSQL proof of migration 0365 on existing ``kb_documents`` rows.

Each case builds the pre-0365 table shape in its own schema, seeds raw rows and
the source-order index states found on tenant databases, then runs the upgrade.
"""

from __future__ import annotations

import importlib
import os
import uuid

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]

_DROPPED = {"embedding_dim", "file_modified_at", "s3_etag", "uploaded_by_user_id"}


@pytest.fixture
def legacy_kb_documents(monkeypatch):
    """A schema holding the pre-0365 ``kb_documents`` table with two chunks, plus the migration module."""
    migration = importlib.import_module("agentflow_core.migrations.versions.0365_kb_documents_fixed_schema")
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    schema = f"m0365_{uuid.uuid4().hex[:12]}"
    kb_id = uuid.uuid4()
    with engine.connect() as connection:
        connection.execute(sa.text(f"CREATE SCHEMA {schema}"))
        connection.execute(sa.text(f"SET search_path TO {schema}, public"))
        connection.execute(
            sa.text(
                """
                CREATE TABLE kb_documents (
                    id VARCHAR(255) PRIMARY KEY,
                    kb_id UUID NOT NULL,
                    document_id VARCHAR(255) NOT NULL,
                    chunk_index INTEGER NOT NULL,
                    content TEXT NOT NULL,
                    chunk_metadata JSONB,
                    embedding vector(1536),
                    embedding_dim INTEGER,
                    source_file VARCHAR(500) NOT NULL,
                    s3_key VARCHAR(1000),
                    file_hash VARCHAR(64),
                    file_modified_at TIMESTAMPTZ,
                    s3_etag VARCHAR(255),
                    uploaded_by_user_id VARCHAR(255)
                )
                """
            )
        )
        connection.execute(
            sa.text(
                "INSERT INTO kb_documents (id, kb_id, document_id, chunk_index, content, chunk_metadata, embedding, "
                "embedding_dim, source_file, s3_key, file_hash, file_modified_at, s3_etag, uploaded_by_user_id) "
                "SELECT :kb || ':doc:' || g, CAST(:kb AS uuid), 'doc', g, 'chunk ' || g, '{\"tag\": \"kept\"}', "
                "array_fill(0.5::real, ARRAY[1536])::vector, 1536, 'doc.md', 'knowledge_bases/' || :kb || '/doc.md', "
                "'hash', now(), 'etag', 'uploader' FROM generate_series(0, 1) AS g"
            ),
            {"kb": str(kb_id)},
        )
        connection.commit()
        context = MigrationContext.configure(connection, opts={"transaction_per_migration": True})
        monkeypatch.setattr(migration, "op", Operations(context))
        try:
            yield migration, connection, context
        finally:
            connection.rollback()
            connection.execute(sa.text(f"DROP SCHEMA {schema} CASCADE"))
            connection.commit()
    engine.dispose()


def _columns(connection) -> set[str]:
    return set(
        connection.execute(
            sa.text(
                "SELECT column_name FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'kb_documents'"
            )
        ).scalars()
    )


def _source_index(connection) -> tuple[int, bool, str] | None:
    row = connection.execute(
        sa.text(
            "SELECT c.oid, i.indisvalid, pg_get_indexdef(c.oid) FROM pg_class c "
            "JOIN pg_index i ON i.indexrelid = c.oid JOIN pg_namespace n ON n.oid = c.relnamespace "
            "WHERE n.nspname = current_schema() AND c.relname = 'idx_kb_documents_src_idx'"
        )
    ).one_or_none()
    return None if row is None else (row[0], row[1], row[2])


def _rows(connection) -> list[tuple]:
    return [
        tuple(row)
        for row in connection.execute(
            sa.text(
                "SELECT id, document_id, chunk_index, content, chunk_metadata, vector_dims(embedding), source_file, "
                "s3_key, file_hash FROM kb_documents ORDER BY id"
            )
        )
    ]


@pytest.mark.parametrize("existing_index", ["missing", "valid", "invalid"])
def test_upgrade_drops_dead_columns_keeps_rows_and_owns_a_valid_source_index(legacy_kb_documents, existing_index):
    migration, connection, context = legacy_kb_documents
    if existing_index == "valid":
        connection.execute(
            sa.text("CREATE INDEX idx_kb_documents_src_idx ON kb_documents (kb_id, source_file, chunk_index)")
        )
        connection.commit()
    if existing_index == "invalid":
        # A unique concurrent build over duplicate keys fails and leaves an invalid index behind,
        # as an interrupted runtime build did.
        connection.execute(sa.text("UPDATE kb_documents SET chunk_index = 0"))
        connection.commit()
        autocommit = connection.execution_options(isolation_level="AUTOCOMMIT")
        with pytest.raises(sa.exc.IntegrityError):
            autocommit.execute(
                sa.text(
                    "CREATE UNIQUE INDEX CONCURRENTLY idx_kb_documents_src_idx "
                    "ON kb_documents (kb_id, source_file, chunk_index)"
                )
            )
        autocommit.rollback()
        connection.execution_options(isolation_level="READ COMMITTED")
        assert _source_index(connection)[1] is False
    before_rows = _rows(connection)
    before_index = _source_index(connection)

    connection.commit()
    with context.begin_transaction(_per_migration=True):
        migration.upgrade()

    assert _columns(connection) & _DROPPED == set()
    assert _rows(connection) == before_rows
    oid, valid, definition = _source_index(connection)
    assert valid is True
    assert definition.endswith("USING btree (kb_id, source_file, chunk_index)")
    if existing_index == "valid":
        assert oid == before_index[0]
    if existing_index == "invalid":
        assert oid != before_index[0]
