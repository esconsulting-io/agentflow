from collections.abc import Iterable
from typing import Any

import pytest

from framework.knowledge.base import Document
from framework.knowledge.vectordb.pgvector_db import DocumentChunkBatch, PGVectorDB

pytestmark = pytest.mark.unit


class _Transaction:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    async def __aenter__(self) -> "_Transaction":
        self.events.append("begin")
        return self

    async def __aexit__(self, exc_type, _exc, _traceback) -> None:
        self.events.append("rollback" if exc_type else "commit")


class _Connection:
    def __init__(self, events: list[str], *, fail_on_insert: bool = False) -> None:
        self.events = events
        self.fail_on_insert = fail_on_insert
        self.insert_calls = 0

    def transaction(self) -> _Transaction:
        return _Transaction(self.events)

    async def fetch(self, query: str, *_args: Any) -> list[dict[str, Any]]:
        self.events.append(f"fetch:{query}")
        return [{"id": "existing", "created_at": "created"}]

    async def execute(self, query: str, *_args: Any) -> str:
        self.events.append(f"execute:{query}")
        return "DELETE 1"

    async def executemany(self, query: str, args: Iterable[tuple[Any, ...]]) -> None:
        if "INSERT INTO" in query:
            self.insert_calls += 1
            self.events.append("insert")
            if self.fail_on_insert and self.insert_calls == 2:
                raise RuntimeError("insert failed")
        else:
            self.events.append("update")
        list(args)


class _Acquire:
    def __init__(self, connection: _Connection) -> None:
        self.connection = connection

    async def __aenter__(self) -> _Connection:
        return self.connection

    async def __aexit__(self, _exc_type, _exc, _traceback) -> None:
        return None


class _Pool:
    def __init__(self, connection: _Connection) -> None:
        self.connection = connection

    def acquire(self) -> _Acquire:
        return _Acquire(self.connection)


def _batch(document_id: str) -> DocumentChunkBatch:
    return DocumentChunkBatch(
        document_id=document_id,
        chunks=[Document(id=f"{document_id}-chunk", content=f"Content {document_id}", metadata={})],
        embeddings=[[0.1, 0.2]],
        file_hash=f"hash-{document_id}",
        source_file=f"{document_id}.html",
        s3_key=f"knowledge_bases/kb-id/{document_id}.html",
    )


async def _skip_bootstrap() -> None:
    return None


@pytest.mark.asyncio
async def test_atomic_website_rebuild_uses_one_transaction_for_all_documents() -> None:
    events: list[str] = []
    connection = _Connection(events)
    vector_db = PGVectorDB(dsn="postgresql://localhost/test", kb_id="kb-id")
    vector_db._pool = _Pool(connection)  # type: ignore[assignment]
    vector_db._bootstrap = _skip_bootstrap  # type: ignore[method-assign]

    deleted_count = await vector_db.replace_all_document_chunks([_batch("one"), _batch("two")])

    assert deleted_count == 1
    assert events[0] == "begin"
    assert events[-1] == "commit"
    assert events.count("begin") == 1
    assert events.count("insert") == 2
    assert any("DELETE FROM kb_documents WHERE kb_id = $1" in event for event in events)


@pytest.mark.asyncio
async def test_atomic_website_rebuild_rolls_back_when_a_document_insert_fails() -> None:
    events: list[str] = []
    connection = _Connection(events, fail_on_insert=True)
    vector_db = PGVectorDB(dsn="postgresql://localhost/test", kb_id="kb-id")
    vector_db._pool = _Pool(connection)  # type: ignore[assignment]
    vector_db._bootstrap = _skip_bootstrap  # type: ignore[method-assign]

    with pytest.raises(RuntimeError, match="insert failed"):
        await vector_db.replace_all_document_chunks([_batch("one"), _batch("two")])

    assert events.count("begin") == 1
    assert events[-1] == "rollback"


@pytest.mark.asyncio
async def test_incremental_document_replace_deletes_only_that_document() -> None:
    events: list[str] = []
    connection = _Connection(events)
    vector_db = PGVectorDB(dsn="postgresql://localhost/test", kb_id="kb-id")
    vector_db._pool = _Pool(connection)  # type: ignore[assignment]
    vector_db._bootstrap = _skip_bootstrap  # type: ignore[method-assign]

    batch = _batch("one")
    await vector_db.add_document_chunks(
        document_id=batch.document_id,
        chunks=batch.chunks,
        embeddings=batch.embeddings,
        file_hash=batch.file_hash,
        source_file=batch.source_file,
        s3_key=batch.s3_key,
    )

    assert any("DELETE FROM kb_documents WHERE kb_id = $1 AND document_id = $2" in event for event in events)
