from __future__ import annotations

from typing import Any

import pytest

from framework.knowledge.knowledge_base import KnowledgeBase
from framework.knowledge.vectordb.pgvector_db import PGVectorDB

pytestmark = [pytest.mark.unit]


class _AcquireContext:
    def __init__(self, conn: _FakeConnection) -> None:
        self.conn = conn

    async def __aenter__(self) -> _FakeConnection:
        return self.conn

    async def __aexit__(self, exc_type: Any, exc: BaseException | None, tb: Any) -> None:
        return None


class _FakePool:
    def __init__(self, conn: _FakeConnection) -> None:
        self.conn = conn

    def acquire(self) -> _AcquireContext:
        return _AcquireContext(self.conn)


class _FakeConnection:
    def __init__(self) -> None:
        self.calls: list[tuple[str, tuple[Any, ...]]] = []

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, params))
        return [
            {
                "id": "doc-1",
                "content": "hello",
                "chunk_metadata": {"category": "Support", "custom": {"team": "platform"}},
            }
        ]


class _FakeVectorDB:
    table_name = "kb_documents"

    def __init__(self) -> None:
        self.conn = _FakeConnection()
        self._pool = _FakePool(self.conn)

    async def _ensure_pool(self) -> None:
        return None

    _parse_row_metadata = staticmethod(PGVectorDB._parse_row_metadata)
    _metadata_value_expression = PGVectorDB._metadata_value_expression

    def _compile_filters(self, _filters: dict[str, Any] | None, *, start_param: int) -> tuple[str, list[Any]]:
        return f"chunk_metadata->>'category' = ${start_param}", ["Support"]


@pytest.mark.asyncio
async def test_list_documents_sql_uses_schema_inferred_kb_id_parameter() -> None:
    kb = KnowledgeBase(name="kb", description="test", source_paths=[], tenant="tenant-a")
    kb._id = "ad760dc1-a344-4ab6-81d3-d85afcbe527b"
    kb._initialized = True
    kb._vector_db = _FakeVectorDB()

    documents = await kb.list_documents(
        metadata_filters={"category": "Support"},
        limit=10,
        offset=5,
        sort_by="category",
        sort_order="desc",
    )

    assert [doc.id for doc in documents] == ["doc-1"]
    assert documents[0].metadata["team"] == "platform"
    assert "custom" not in documents[0].metadata
    sql, params = kb._vector_db.conn.calls[0]
    assert "WHERE kb_id = $1 AND chunk_metadata->>'category' = $2" in sql
    assert "ORDER BY CASE WHEN COALESCE((jsonb_typeof(chunk_metadata->'custom') = 'object'" in sql
    assert "THEN chunk_metadata->'custom'->> $3::text ELSE chunk_metadata->> $3::text END DESC" in sql
    assert "LIMIT $4 OFFSET $5" in sql
    assert params == ("ad760dc1-a344-4ab6-81d3-d85afcbe527b", "Support", "category", 10, 5)
