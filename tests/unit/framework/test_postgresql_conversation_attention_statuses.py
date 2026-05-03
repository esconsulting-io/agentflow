from __future__ import annotations

from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql

from framework.database.base import DatabaseConfig
from framework.database.migration_models import Conversation
from framework.database.postgresql import PostgreSQLDatabase


class _RowsResult:
    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[str, str]]:
        return self._rows


class _CapturingSession:
    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self.rows = rows
        self.statement = None

    async def execute(self, statement: Any) -> _RowsResult:
        self.statement = statement
        return _RowsResult(self.rows)


def _make_db() -> PostgreSQLDatabase:
    return PostgreSQLDatabase(
        DatabaseConfig(
            database_type="postgresql",
            connection_string="postgresql+asyncpg://example/db",
        )
    )


def _compile_sql(statement: Any) -> str:
    return str(
        statement.compile(
            dialect=postgresql.dialect(),
            compile_kwargs={"literal_binds": True},
        )
    )


@pytest.mark.asyncio
async def test_conversation_attention_statuses_prefers_highest_priority_visible_marker() -> None:
    db = _make_db()
    session = _CapturingSession(
        [
            ("conv_priority", "needs_review"),
            ("conv_priority", "needs_reply"),
            ("conv_priority", "needs_approval"),
            ("conv_review", "needs_review"),
        ]
    )

    statuses = await db._conversation_attention_statuses(
        session,  # type: ignore[arg-type]
        ["conv_priority", "conv_review"],
        user_id="auth0|viewer",
    )

    assert statuses == {
        "conv_priority": "needs_approval",
        "conv_review": "needs_review",
    }

    sql = _compile_sql(session.statement)
    assert "conversation_markers.conversation_id IN ('conv_priority', 'conv_review')" in sql
    assert "conversation_markers.state = 'active'" in sql
    assert "conversation_markers.kind IN ('needs_approval', 'needs_reply', 'needs_review')" in sql
    assert "conversation_markers.expires_at IS NULL" in sql
    assert "conversation_markers.expires_at >" in sql
    assert "conversation_markers.user_id = 'auth0|viewer'" in sql
    assert "conversation_markers.user_id IS NULL" in sql


@pytest.mark.asyncio
async def test_conversation_attention_statuses_without_viewer_limits_to_global_markers() -> None:
    db = _make_db()
    session = _CapturingSession([("conv_global", "needs_reply")])

    statuses = await db._conversation_attention_statuses(
        session,  # type: ignore[arg-type]
        ["conv_global"],
    )

    assert statuses == {"conv_global": "needs_reply"}

    sql = _compile_sql(session.statement)
    assert "conversation_markers.user_id IS NULL" in sql
    assert "conversation_markers.user_id =" not in sql


def test_attention_status_filter_needs_reply_excludes_needs_approval() -> None:
    db = _make_db()
    stmt = select(Conversation.id).where(
        *db._conversation_list_filters(
            attention_status="needs_reply",
            attention_user_id="auth0|viewer",
        )
    )

    sql = _compile_sql(stmt)
    assert "conversation_markers.kind = 'needs_reply'" in sql
    assert "conversation_markers.kind = 'needs_approval'" in sql
    assert "conversation_markers.kind = 'needs_review'" not in sql
    assert sql.count("NOT (EXISTS") == 1


def test_attention_status_filter_needs_review_excludes_higher_priority_markers() -> None:
    db = _make_db()
    stmt = select(Conversation.id).where(
        *db._conversation_list_filters(
            attention_status="needs_review",
            attention_user_id="auth0|viewer",
        )
    )

    sql = _compile_sql(stmt)
    assert "conversation_markers.kind = 'needs_review'" in sql
    assert "conversation_markers.kind = 'needs_reply'" in sql
    assert "conversation_markers.kind = 'needs_approval'" in sql
    assert sql.count("NOT (EXISTS") == 2
