"""Unit coverage for bounded, exact-document viewer reconstruction."""

from __future__ import annotations

from typing import Any

import pytest

import framework.knowledge.kb_document_lookup as kb_document_lookup

pytestmark = pytest.mark.asyncio


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def mappings(self) -> _FakeResult:
        return self

    def all(self) -> list[dict[str, Any]]:
        return self._rows

    def fetchone(self) -> dict[str, Any] | None:
        return _FakeRow(self._rows[0]) if self._rows else None


class _FakeRow(dict[str, Any]):
    @property
    def _mapping(self) -> _FakeRow:
        return self


class _FakeSession:
    def __init__(self, rows: list[dict[str, Any]], state: dict[str, Any]) -> None:
        self._rows = rows
        self._state = state

    async def __aenter__(self) -> _FakeSession:
        return self

    async def __aexit__(self, *_args: Any) -> None:
        return None

    async def execute(self, statement: Any, params: dict[str, Any]) -> _FakeResult:
        self._state["sql"] = str(statement)
        self._state["params"] = params
        return _FakeResult(self._rows)


class _FakeDatabase:
    def __init__(self, rows: list[dict[str, Any]], state: dict[str, Any]) -> None:
        self._rows = rows
        self._state = state

    def async_session_factory(self) -> _FakeSession:
        return _FakeSession(self._rows, self._state)


async def test_reconstructs_exact_document_in_deterministic_chunk_order(monkeypatch: pytest.MonkeyPatch):
    state: dict[str, Any] = {}
    rows = [
        {
            "document_id": "doc-url",
            "source_file": "https://example.com/docs",
            "s3_key": "",
            "content": "first",
            "chunk_index": 0,
            "id": "chunk-a",
        },
        {
            "document_id": "doc-url",
            "source_file": "https://example.com/docs",
            "s3_key": "",
            "content": "second",
            "chunk_index": 1,
            "id": "chunk-b",
        },
    ]

    async def _get_database() -> _FakeDatabase:
        return _FakeDatabase(rows, state)

    monkeypatch.setattr(kb_document_lookup, "get_database", _get_database)

    reconstructed = await kb_document_lookup.reconstruct_kb_document_content(
        kb_id="kb-db-id",
        document_id="doc-url",
    )

    assert reconstructed == {
        "document_id": "doc-url",
        "file_path": "https://example.com/docs",
        "s3_key": "",
        "content": "first\n\nsecond",
    }
    assert state["params"] == {
        "kb_id": "kb-db-id",
        "document_id": "doc-url",
        "max_chunks": kb_document_lookup.KB_DOCUMENT_VIEWER_MAX_CHUNKS + 1,
        "max_chunk_chars": kb_document_lookup.KB_DOCUMENT_VIEWER_MAX_CHUNK_CHARS + 1,
    }
    assert "WHERE kb_id = :kb_id AND document_id = :document_id" in state["sql"]
    assert "ORDER BY chunk_index ASC, id ASC" in state["sql"]
    assert "LEFT(content, :max_chunk_chars)" in state["sql"]


async def test_lookup_returns_source_type_for_synthetic_website_storage(monkeypatch: pytest.MonkeyPatch):
    state: dict[str, Any] = {}
    rows = [
        {
            "document_id": "doc-url",
            "source_file": "https://github.com/",
            "s3_key": "synthetic/website/doc-url.html",
            "source_type": "website",
        }
    ]

    async def _get_database() -> _FakeDatabase:
        return _FakeDatabase(rows, state)

    monkeypatch.setattr(kb_document_lookup, "get_database", _get_database)

    reference = await kb_document_lookup.lookup_kb_document_reference(
        kb_id="kb-db-id",
        document_id="doc-url",
        file_path=None,
    )

    assert reference == {
        "document_id": "doc-url",
        "file_path": "https://github.com/",
        "source_file": "https://github.com/",
        "s3_key": "synthetic/website/doc-url.html",
        "source_type": "website",
    }
    assert "MAX(NULLIF(chunk_metadata->>'source_type', '')) AS source_type" in state["sql"]


async def test_reconstruction_rejects_more_than_bounded_chunk_count(monkeypatch: pytest.MonkeyPatch):
    rows = [
        {
            "document_id": "doc-url",
            "source_file": "https://example.com/docs",
            "s3_key": "",
            "content": "chunk",
            "chunk_index": index,
            "id": f"chunk-{index}",
        }
        for index in range(kb_document_lookup.KB_DOCUMENT_VIEWER_MAX_CHUNKS + 1)
    ]

    async def _get_database() -> _FakeDatabase:
        return _FakeDatabase(rows, {})

    monkeypatch.setattr(kb_document_lookup, "get_database", _get_database)

    with pytest.raises(kb_document_lookup.KBDocumentReconstructionLimitError, match="chunk limit"):
        await kb_document_lookup.reconstruct_kb_document_content(kb_id="kb-db-id", document_id="doc-url")


async def test_reconstruction_counts_join_separators_in_content_limit(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(kb_document_lookup, "KB_DOCUMENT_VIEWER_MAX_CONTENT_CHARS", 5)
    rows = [
        {
            "document_id": "doc-url",
            "source_file": "https://example.com/docs",
            "s3_key": "",
            "content": "abc",
            "chunk_index": 0,
            "id": "chunk-a",
        },
        {
            "document_id": "doc-url",
            "source_file": "https://example.com/docs",
            "s3_key": "",
            "content": "de",
            "chunk_index": 1,
            "id": "chunk-b",
        },
    ]

    async def _get_database() -> _FakeDatabase:
        return _FakeDatabase(rows, {})

    monkeypatch.setattr(kb_document_lookup, "get_database", _get_database)

    with pytest.raises(kb_document_lookup.KBDocumentReconstructionLimitError, match="content limit"):
        await kb_document_lookup.reconstruct_kb_document_content(kb_id="kb-db-id", document_id="doc-url")
