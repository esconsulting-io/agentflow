from unittest.mock import AsyncMock

import pytest

from framework.knowledge import kb_lookup
from framework.knowledge.knowledge_base import KnowledgeBase

pytestmark = pytest.mark.unit


class _EmptyResult:
    def scalar_one_or_none(self):
        return None

    def scalars(self):
        return self

    def all(self):
        return []


class _Session:
    def __init__(self, statements: list[object]) -> None:
        self._statements = statements

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc_info):
        return None

    async def execute(self, statement):
        self._statements.append(statement)
        return _EmptyResult()


class _Db:
    def __init__(self, statements: list[object]) -> None:
        self._statements = statements

    def async_session_factory(self):
        return _Session(self._statements)


def _sql(statement: object) -> str:
    return str(statement).lower()


@pytest.mark.asyncio
async def test_kb_lookup_list_filters_inactive_rows(monkeypatch):
    statements: list[object] = []
    monkeypatch.setattr(
        "framework.database.connection.get_database",
        AsyncMock(return_value=_Db(statements)),
    )

    assert await kb_lookup.list_knowledge_bases() == []

    assert "knowledge_bases.is_active is true" in _sql(statements[0])
    assert "knowledge_bases.available is true" in _sql(statements[0])


@pytest.mark.asyncio
async def test_kb_lookup_by_name_filters_inactive_rows(monkeypatch):
    statements: list[object] = []
    monkeypatch.setattr(
        "framework.database.connection.get_database",
        AsyncMock(return_value=_Db(statements)),
    )

    assert await kb_lookup.load_knowledge_base_by_name("hidden") is None

    assert "knowledge_bases.is_active is true" in _sql(statements[0])
    assert "knowledge_bases.available is true" in _sql(statements[0])


@pytest.mark.asyncio
async def test_knowledge_base_class_load_filters_inactive_rows(monkeypatch):
    statements: list[object] = []
    monkeypatch.setattr(
        "framework.knowledge.knowledge_base.get_database",
        AsyncMock(return_value=_Db(statements)),
    )

    assert await KnowledgeBase.load_from_database("550e8400-e29b-41d4-a716-446655440000") is None

    assert "knowledge_bases.is_active is true" in _sql(statements[0])
    assert "knowledge_bases.available is true" in _sql(statements[0])


@pytest.mark.asyncio
async def test_management_lookup_can_include_unavailable_rows(monkeypatch):
    statements: list[object] = []
    monkeypatch.setattr(
        "framework.database.connection.get_database",
        AsyncMock(return_value=_Db(statements)),
    )

    assert await kb_lookup.list_knowledge_bases(include_unavailable=True) == []

    assert "knowledge_bases.is_active is true" in _sql(statements[0])
    assert "knowledge_bases.available is true" not in _sql(statements[0])


@pytest.mark.asyncio
async def test_lifecycle_recovery_can_load_an_unpublished_row(monkeypatch):
    statements: list[object] = []
    monkeypatch.setattr(
        "framework.knowledge.knowledge_base.get_database",
        AsyncMock(return_value=_Db(statements)),
    )

    assert (
        await kb_lookup.load_provisional_knowledge_base_without_initialization("550e8400-e29b-41d4-a716-446655440000")
        is None
    )

    assert "knowledge_bases.is_active is true" not in _sql(statements[0])
    assert "knowledge_bases.available is true" not in _sql(statements[0])


@pytest.mark.asyncio
async def test_metadata_lookup_does_not_resolve_unavailable_runtime_source(monkeypatch):
    """Authorization must inspect persisted metadata even when runtime source resolution fails."""
    statements = []
    source = AsyncMock(side_effect=RuntimeError("source unavailable"))
    monkeypatch.setattr("framework.knowledge.knowledge_base.get_database", AsyncMock(return_value=_Db(statements)))
    monkeypatch.setattr("framework.evals.knowledge.resolve_knowledge_source", source)
    assert await kb_lookup.load_knowledge_base_without_initialization("550e8400-e29b-41d4-a716-446655440000") is None
    source.assert_not_awaited()
    assert "knowledge_bases.is_active is true" in _sql(statements[0])
