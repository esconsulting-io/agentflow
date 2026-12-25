"""Revision 0368 strips the KB-side numbering and document-uuid keys from chunk metadata and nothing else."""

from __future__ import annotations

import importlib
import json
import os

from alembic.migration import MigrationContext
from alembic.operations import Operations
import pytest
import sqlalchemy as sa

from agentflow_core.database.connection import parse_database_url

pytestmark = [pytest.mark.integration, pytest.mark.database]


def test_upgrade_strips_numbering_keys_keeps_identity_and_other_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    migration = importlib.import_module("agentflow_core.migrations.versions.0368_strip_kb_chunk_numbering_keys")
    url = parse_database_url(os.environ["DATABASE_URL"]).connection_string.replace("+asyncpg", "+psycopg")
    engine = sa.create_engine(url)
    rows = {
        "kb:full-build:0": (
            "doc-a",
            0,
            {
                "kb_chunk_index": 4,
                "total_kb_chunks": 9,
                "document_uuid": "full-build",
                "section_title": "Audits",
                "kb_cache_fingerprint": "f1",
            },
        ),
        "kb:partial:0": ("doc-b", 0, {"total_kb_chunks": 9, "file_name": "b.md"}),
        "kb:incremental:1": ("doc-c", 1, {"section_title": "Escalation"}),
        "kb:empty:0": ("doc-d", 0, {}),
        "kb:null:0": ("doc-e", 0, None),
    }

    try:
        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "CREATE TEMP TABLE kb_documents "
                    "(id text PRIMARY KEY, document_id text, chunk_index integer, chunk_metadata jsonb) ON COMMIT DROP"
                )
            )
            connection.execute(
                sa.text("INSERT INTO kb_documents VALUES (:id, :document_id, :chunk_index, CAST(:metadata AS jsonb))"),
                [
                    {
                        "id": chunk_id,
                        "document_id": document_id,
                        "chunk_index": chunk_index,
                        "metadata": None if metadata is None else json.dumps(metadata),
                    }
                    for chunk_id, (document_id, chunk_index, metadata) in rows.items()
                ],
            )
            monkeypatch.setattr(migration, "op", Operations(MigrationContext.configure(connection)))

            migration.upgrade()
            migration.upgrade()

            stored = {
                row.id: (row.document_id, row.chunk_index, row.chunk_metadata)
                for row in connection.execute(
                    sa.text("SELECT id, document_id, chunk_index, chunk_metadata FROM kb_documents")
                )
            }
    finally:
        engine.dispose()

    assert stored == {
        "kb:full-build:0": ("doc-a", 0, {"section_title": "Audits", "kb_cache_fingerprint": "f1"}),
        "kb:partial:0": ("doc-b", 0, {"file_name": "b.md"}),
        "kb:incremental:1": ("doc-c", 1, {"section_title": "Escalation"}),
        "kb:empty:0": ("doc-d", 0, {}),
        "kb:null:0": ("doc-e", 0, None),
    }
