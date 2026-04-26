"""Unit tests for PostgreSQLDatabase.mark_conversation_read.

Pins the exact SQL emitted: a single UPDATE...RETURNING scoped to owner OR
``extra_metadata->>'triggered_by_user_id'``. The endpoint test in
``tests/component/endpoints/test_conversations_endpoint.py`` covers the wire
behavior; this test pins the contract at the SQL boundary so a refactor
cannot silently drop the trigger-actor branch (which would lock workflow
recipients out of marking their own journey-sourced chats as read).
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from framework.database.base import DatabaseConfig
from framework.database.postgresql import PostgreSQLDatabase


class _FakeRow:
    def __init__(self, last_read_at):
        self.last_read_at = last_read_at


class _FakeExecuteResult:
    def __init__(self, *, row=None):
        self._row = row

    def first(self):
        return self._row


class _FakeSession:
    def __init__(self, captured: dict[str, object], row=None) -> None:
        self._captured = captured
        self._row = row
        self._closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt, params=None):
        self._captured.setdefault("execute_calls", []).append({"stmt": stmt, "params": params})
        if params is not None:
            self._captured["stmt"] = stmt
            self._captured["params"] = params
        else:
            self._captured["marker_upsert_stmt"] = stmt
        return _FakeExecuteResult(row=self._row)

    async def commit(self):
        self._captured["committed"] = True


class _FakeSessionFactory:
    def __init__(self, captured: dict[str, object], row=None) -> None:
        self._captured = captured
        self._row = row

    def __call__(self):
        return _FakeSession(self._captured, row=self._row)


def _make_db() -> PostgreSQLDatabase:
    return PostgreSQLDatabase(
        DatabaseConfig(
            database_type="postgresql",
            connection_string="postgresql+asyncpg://example/db",
        )
    )


@pytest.mark.asyncio
async def test_mark_conversation_read_returns_stamped_timestamp():
    stamped = datetime(2026, 4, 26, 12, 0, tzinfo=timezone.utc)
    captured: dict[str, object] = {}
    db = _make_db()
    db._async_session_factory = _FakeSessionFactory(captured, row=_FakeRow(stamped))

    result = await db.mark_conversation_read("conv_1", "auth0|user_a")

    assert result == stamped
    assert captured["committed"] is True
    params = captured["params"]
    assert params["conversation_id"] == "conv_1"
    assert params["user_id"] == "auth0|user_a"
    assert isinstance(params["now"], datetime)
    marker_sql = str(captured["marker_upsert_stmt"])
    assert "INSERT INTO conversation_markers" in marker_sql
    assert "ON CONFLICT" in marker_sql
    assert "read_cursor" in captured["marker_upsert_stmt"].compile().params.values()


@pytest.mark.asyncio
async def test_mark_conversation_read_returns_none_when_no_row_matches():
    captured: dict[str, object] = {}
    db = _make_db()
    db._async_session_factory = _FakeSessionFactory(captured, row=None)

    result = await db.mark_conversation_read("conv_missing", "auth0|user_b")

    assert result is None
    # Even on miss we still commit (the txn is a no-op but we don't want
    # to leave a transaction open on this connection).
    assert captured["committed"] is True


@pytest.mark.asyncio
async def test_mark_conversation_read_sql_scopes_to_owner_or_trigger_actor():
    """Pin the SQL: must update by id AND (user_id matches OR
    triggered_by_user_id matches), and must use RETURNING last_read_at.

    Stringified text() shows the literal SQL, so this guards the WHERE
    clause shape against silent refactors.
    """
    captured: dict[str, object] = {}
    db = _make_db()
    db._async_session_factory = _FakeSessionFactory(captured, row=None)

    await db.mark_conversation_read("conv_test", "auth0|viewer")

    stmt = captured["stmt"]
    sql = str(stmt)
    assert "UPDATE conversations" in sql
    assert "SET last_read_at = :now" in sql
    assert "WHERE id = :conversation_id" in sql
    assert "user_id = :user_id" in sql
    assert "triggered_by_user_id" in sql
    assert "RETURNING last_read_at" in sql
