"""fetch_document_by_id must never run an unscoped chunk lookup.

Without a kb_id the fallback ``WHERE id = $1`` read chunks from every KB
sharing the table — a same-tenant cross-KB read reachable via
``GET /knowledge-bases/{id}/chunks/{chunk_id}``.
"""

from unittest.mock import AsyncMock

import pytest

from framework.knowledge.vectordb.pgvector_db import PGVectorDB

pytestmark = pytest.mark.unit


class _FakeConnection:
    def __init__(self, row: dict | None) -> None:
        self.row = row
        self.queries: list[tuple[str, tuple]] = []

    async def fetchrow(self, sql: str, *params):
        self.queries.append((sql, params))
        return self.row

    async def fetchval(self, sql: str, *params):
        self.queries.append((sql, params))
        return 1

    async def fetch(self, sql: str, *params):
        self.queries.append((sql, params))
        return []


class _FakeAcquire:
    def __init__(self, connection: _FakeConnection) -> None:
        self.connection = connection

    async def __aenter__(self) -> _FakeConnection:
        return self.connection

    async def __aexit__(self, *_exc_info) -> bool:
        return False


class _FakePool:
    def __init__(self, connection: _FakeConnection) -> None:
        self.connection = connection

    def acquire(self) -> _FakeAcquire:
        return _FakeAcquire(self.connection)


def _db(kb_id: str | None, row: dict | None) -> tuple[PGVectorDB, _FakeConnection]:
    db = PGVectorDB(dsn="postgresql://fake/db", kb_id=kb_id)
    connection = _FakeConnection(row)
    db._pool = _FakePool(connection)  # type: ignore[assignment]
    db._ensure_pool = AsyncMock()  # type: ignore[method-assign]
    return db, connection


@pytest.mark.asyncio
async def test_fetch_document_by_id_without_kb_scope_raises_before_querying():
    cross_kb_row = {
        "id": "chunk-from-other-kb",
        "content": "leaked content",
        "chunk_metadata": {},
        "source_file": "other.txt",
        "document_id": "doc-other",
        "chunk_index": 0,
        "s3_key": None,
    }
    db, connection = _db(kb_id=None, row=cross_kb_row)

    with pytest.raises(RuntimeError, match="KB-scoped"):
        await db.fetch_document_by_id("chunk-from-other-kb")

    assert connection.queries == []


@pytest.mark.asyncio
async def test_fetch_document_by_id_scopes_query_to_kb():
    row = {
        "id": "chunk-1",
        "content": "scoped content",
        "chunk_metadata": {},
        "source_file": "a.txt",
        "document_id": "doc-1",
        "chunk_index": 0,
        "s3_key": None,
    }
    db, connection = _db(kb_id="kb-1", row=row)

    doc = await db.fetch_document_by_id("chunk-1")

    assert doc is not None
    assert doc.id == "chunk-1"
    (sql, params) = connection.queries[0]
    assert "WHERE id = $1 AND kb_id = $2" in sql
    assert params == ("chunk-1", "kb-1")


@pytest.mark.asyncio
async def test_fetch_chunk_page_matches_exact_source_identity():
    db, connection = _db(kb_id="kb-1", row=None)

    total_count, documents = await db.fetch_chunk_page(
        page=2,
        page_size=10,
        source_file="reports/100%.txt",
    )

    assert (total_count, documents) == (1, [])
    count_sql, count_params = connection.queries[0]
    page_sql, page_params = connection.queries[1]
    assert "COALESCE(source_file, chunk_metadata->>'source_file') = $2" in count_sql
    assert "LIKE" not in count_sql
    assert count_params == ("kb-1", "reports/100%.txt")
    assert page_params == ("kb-1", "reports/100%.txt", 10, 10)


@pytest.mark.asyncio
async def test_fetch_chunk_page_keeps_authoritative_document_identity_for_viewers():
    row = {
        "id": "chunk-1",
        "content": "content",
        "chunk_metadata": {},
        "source_file": "notes.txt",
        "document_id": "doc-1",
        "chunk_index": 0,
        "s3_key": "knowledge_bases/kb-1/notes.txt",
    }
    db, connection = _db(kb_id="kb-1", row=row)
    connection.fetch = AsyncMock(return_value=[row])  # type: ignore[method-assign]

    _total_count, documents = await db.fetch_chunk_page(page=1, page_size=20)

    assert documents[0].metadata["source_file"] == "notes.txt"
    assert documents[0].metadata["document_id"] == "doc-1"
    assert documents[0].metadata["s3_key"] == "knowledge_bases/kb-1/notes.txt"
    assert "document_id" in connection.fetch.await_args.args[0]


@pytest.mark.asyncio
async def test_fetch_chunk_page_filters_denied_managed_files_before_count_and_pagination():
    db, connection = _db(kb_id="kb-1", row=None)

    await db.fetch_chunk_page(
        page=1,
        page_size=2,
        denied_resource_ids=["denied-doc", "denied.md"],
    )

    count_sql, count_params = connection.queries[0]
    page_sql, page_params = connection.queries[1]
    for sql in (count_sql, page_sql):
        assert "document_id" in sql
        assert "source_file" in sql
        assert "chunk_metadata->>'filename'" in sql
        assert "<> ALL($2::text[])" in sql
    assert count_params == ("kb-1", ["denied-doc", "denied.md"])
    assert page_params == ("kb-1", ["denied-doc", "denied.md"], 2, 0)
