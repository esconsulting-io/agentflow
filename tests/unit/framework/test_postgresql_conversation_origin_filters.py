from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy.dialects import postgresql

from framework.database.base import DatabaseConfig
from framework.database.postgresql import PostgreSQLDatabase


class _EmptyScalarResult:
    def all(self) -> list[Any]:
        return []


class _EmptyExecuteResult:
    def scalars(self) -> _EmptyScalarResult:
        return _EmptyScalarResult()


class _CapturingSession:
    def __init__(self) -> None:
        self.statement = None

    async def execute(self, statement):
        self.statement = statement
        return _EmptyExecuteResult()


class _SessionContext:
    def __init__(self, session: _CapturingSession) -> None:
        self.session = session

    async def __aenter__(self) -> _CapturingSession:
        return self.session

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


def _make_db() -> PostgreSQLDatabase:
    return PostgreSQLDatabase(
        DatabaseConfig(
            database_type="postgresql",
            connection_string="postgresql+asyncpg://example/db",
        )
    )


def _compile_sql(statement) -> str:
    return str(
        statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


@pytest.mark.asyncio
async def test_list_conversations_source_filters_use_promoted_column_with_metadata_fallback() -> None:
    db = _make_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.list_conversations(source="sidebar", exclude_source="journey")

    sql = _compile_sql(session.statement)
    assert "coalesce(conversations.source" in sql
    assert "conversations.extra_metadata ->> 'source'" in sql
    assert "= 'sidebar'" in sql
    assert "!= 'journey'" in sql


@pytest.mark.asyncio
async def test_list_conversations_source_ref_filter_checks_promoted_and_legacy_metadata() -> None:
    db = _make_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.list_conversations(source_ref_id="playbook_123")

    sql = _compile_sql(session.statement)
    assert "conversations.source_metadata" in sql
    assert "source_ref" in sql
    assert "playbookUuid" in sql
    assert "playbook_uuid" in sql
    assert "conversations.extra_metadata" in sql
    assert "playbook_123" in sql


@pytest.mark.asyncio
async def test_search_conversations_filters_to_visible_flat_messages() -> None:
    db = _make_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.search_conversations("renewal", user_id="auth0|user_test")

    sql = _compile_sql(session.statement)
    assert "conversation_parts.parent_call_id IS NULL" in sql
    assert "conversation_parts.extra_metadata->>'ui_hidden'" in sql
    assert "conversation_parts.extra_metadata->>'hidden'" in sql
    assert "conversation_parts.extra_metadata->>'injected'" in sql
