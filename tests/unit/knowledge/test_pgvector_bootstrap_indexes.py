from __future__ import annotations

from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from framework.knowledge.vectordb.pgvector_db import PGVectorDB

pytestmark = pytest.mark.unit


class _Connection:
    def __init__(self) -> None:
        self.statements: list[str] = []

    async def execute(self, statement: str) -> str:
        self.statements.append(" ".join(statement.split()))
        return "OK"


class _Acquire:
    def __init__(self, connection: _Connection) -> None:
        self.connection = connection

    async def __aenter__(self) -> _Connection:
        return self.connection

    async def __aexit__(self, *_args: object) -> None:
        return None


class _Pool:
    def __init__(self, connection: _Connection) -> None:
        self.connection = connection

    def acquire(self) -> _Acquire:
        return _Acquire(self.connection)


@pytest.mark.asyncio
async def test_bootstrap_does_not_recreate_migration_owned_duplicate_indexes() -> None:
    connection = _Connection()
    vector_db = PGVectorDB(table_name="kb_documents", dsn="postgresql://localhost/test", kb_id=str(uuid4()))
    vector_db._pool = _Pool(connection)  # type: ignore[assignment]
    vector_db._ensure_pool = AsyncMock()  # type: ignore[method-assign]
    vector_db._create_vector_index = AsyncMock()  # type: ignore[method-assign]

    await vector_db._bootstrap()

    joined = "\n".join(connection.statements)
    assert "idx_kb_documents_kb ON" not in joined
    assert "idx_kb_documents_doc_idx" not in joined
    assert "idx_kb_documents_src_idx" in joined
    assert "idx_kb_documents_meta" in joined
    assert "idx_kb_documents_custom_meta" not in joined
    assert "idx_kb_documents_fts" in joined


@pytest.mark.asyncio
async def test_bootstrap_keeps_lookup_indexes_for_unmigrated_custom_tables() -> None:
    connection = _Connection()
    vector_db = PGVectorDB(table_name="kb_test", dsn="postgresql://localhost/test", kb_id=str(uuid4()))
    vector_db._pool = _Pool(connection)  # type: ignore[assignment]
    vector_db._ensure_pool = AsyncMock()  # type: ignore[method-assign]
    vector_db._create_vector_index = AsyncMock()  # type: ignore[method-assign]

    await vector_db._bootstrap()

    joined = "\n".join(connection.statements)
    assert "idx_kb_test_kb ON kb_test(kb_id)" in joined
    assert "idx_kb_test_doc_idx ON kb_test(kb_id, document_id, chunk_index)" in joined
