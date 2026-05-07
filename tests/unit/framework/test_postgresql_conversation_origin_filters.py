from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select

from framework.database.migration_models import Conversation
from tests.utils.postgresql_helpers import compile_postgresql_sql, make_postgresql_db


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


@pytest.mark.asyncio
async def test_list_conversations_source_filters_use_promoted_column_with_metadata_fallback() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.list_conversations(source="sidebar", exclude_source="journey")

    sql = compile_postgresql_sql(session.statement)
    assert "coalesce(conversations.source" in sql
    assert "conversations.extra_metadata ->> 'source'" in sql
    assert "= 'sidebar'" in sql
    assert "!= 'journey'" in sql


@pytest.mark.asyncio
async def test_list_conversations_can_exclude_multiple_sources() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.list_conversations(exclude_source="sidebar, day-at-a-glance")

    sql = compile_postgresql_sql(session.statement)
    assert "coalesce(conversations.source" in sql
    assert "NOT IN ('sidebar', 'day-at-a-glance')" in sql


@pytest.mark.asyncio
async def test_list_conversations_source_ref_filter_checks_promoted_and_legacy_metadata() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.list_conversations(source_ref_id="playbook_123")

    sql = compile_postgresql_sql(session.statement)
    assert "conversations.source_metadata" in sql
    assert "source_ref" in sql
    assert "playbookUuid" in sql
    assert "playbook_uuid" in sql
    assert "conversations.extra_metadata" in sql
    assert "playbook_123" in sql


@pytest.mark.asyncio
async def test_search_conversations_filters_to_visible_flat_messages() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.search_conversations("renewal", user_id="auth0|user_test", exclude_source="day-at-a-glance")

    sql = compile_postgresql_sql(session.statement)
    assert "coalesce(conversations.source" in sql
    assert "!= 'day-at-a-glance'" in sql
    assert "conversation_parts.parent_call_id IS NULL" in sql
    assert "conversation_parts.extra_metadata->>'ui_hidden'" in sql
    assert "conversation_parts.extra_metadata->>'hidden'" in sql
    assert "conversation_parts.extra_metadata->>'injected'" in sql


def test_attention_status_filter_uses_priority_and_viewer_scope() -> None:
    db = make_postgresql_db()
    stmt = select(Conversation.id).where(
        *db._conversation_list_filters(
            attention_status="needs_review",
            attention_user_id="auth0|user_test",
        )
    )

    sql = compile_postgresql_sql(stmt)
    assert "needs_review" in sql
    assert "needs_approval" in sql
    assert "needs_reply" in sql
    assert "conversation_markers.user_id = 'auth0|user_test'" in sql
    assert "conversation_markers.user_id IS NULL" in sql


def test_attention_status_none_excludes_any_active_attention_marker() -> None:
    db = make_postgresql_db()
    stmt = select(Conversation.id).where(
        *db._conversation_list_filters(
            attention_status="none",
            attention_user_id="auth0|user_test",
        )
    )

    sql = compile_postgresql_sql(stmt)
    assert "needs_approval" in sql
    assert "needs_reply" in sql
    assert "needs_review" in sql
    assert "NOT (EXISTS" in sql


def test_attention_status_without_viewer_only_considers_global_markers() -> None:
    db = make_postgresql_db()
    stmt = select(Conversation.id).where(*db._conversation_list_filters(attention_status="needs_reply"))

    sql = compile_postgresql_sql(stmt)
    assert "conversation_markers.user_id IS NULL" in sql
    assert "conversation_markers.user_id =" not in sql
