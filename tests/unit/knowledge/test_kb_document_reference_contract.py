"""Unit coverage for the exact KB document reference contract."""

from __future__ import annotations

from typing import Any

import pytest

import framework.knowledge.kb_document_lookup as kb_document_lookup

pytestmark = pytest.mark.asyncio


class _FakeResult:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def fetchone(self) -> _FakeRow | None:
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


async def test_lookup_returns_source_type_for_persisted_website_source(monkeypatch: pytest.MonkeyPatch) -> None:
    state: dict[str, Any] = {}
    rows = [
        {
            "document_id": "doc-url",
            "source_file": "https://github.com/",
            "s3_key": "knowledge_bases/kb-db-id/doc-url.txt",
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
        "s3_key": "knowledge_bases/kb-db-id/doc-url.txt",
        "source_type": "website",
    }
    assert "MAX(NULLIF(chunk_metadata->>'source_type', '')) AS source_type" in state["sql"]
    assert "COUNT(DISTINCT s3_key)" in state["sql"]
    assert "ELSE NULL" in state["sql"]
    assert state["params"] == {"kb_id": "kb-db-id", "document_id": "doc-url"}
