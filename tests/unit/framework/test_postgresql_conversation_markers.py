from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from agentflow_core.database.conversation_marker_store import ConversationMarkerStore
from tests.utils.postgresql_helpers import compile_postgresql_sql, make_postgresql_db


class _ScalarResult:
    def __init__(self, markers: list[Any]) -> None:
        self._markers = markers

    def all(self) -> list[Any]:
        return self._markers


class _ExecuteResult:
    def __init__(self, markers: list[Any]) -> None:
        self._markers = markers

    def scalars(self) -> _ScalarResult:
        return _ScalarResult(self._markers)


class _CapturingSession:
    def __init__(self, markers: list[Any]) -> None:
        self.markers = markers
        self.statements: list[Any] = []

    async def execute(self, statement: Any) -> _ExecuteResult:
        self.statements.append(statement)
        return _ExecuteResult(self.markers)


class _SessionContext:
    def __init__(self, session: _CapturingSession) -> None:
        self.session = session

    async def __aenter__(self) -> _CapturingSession:
        return self.session

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        return None


async def test_list_conversation_markers_for_conversations_executes_one_partitioned_query() -> None:
    db = make_postgresql_db()
    now = datetime.now(timezone.utc)
    marker = SimpleNamespace(
        id="marker-one",
        conversation_id="conv-one",
        user_id=None,
        kind="needs_reply",
        state="active",
        source_type="question_request",
        source_id="question-one",
        value={"job_id": "job-one"},
        created_at=now,
        updated_at=now,
        resolved_at=None,
    )
    session = _CapturingSession([marker])
    db.async_session_factory = lambda: _SessionContext(session)  # type: ignore[arg-type]

    markers = await ConversationMarkerStore(db).list_conversation_markers_for_conversations(
        ["conv-two", "conv-one"],
        user_id="auth0|viewer",
        state="active",
        limit_per_conversation=200,
    )

    assert [stored.id for stored in markers] == ["marker-one"]
    assert len(session.statements) == 1
    sql = compile_postgresql_sql(session.statements[0])
    assert "conversation_markers.conversation_id IN ('conv-two', 'conv-one')" in sql
    assert "conversation_markers.user_id = 'auth0|viewer' OR conversation_markers.user_id IS NULL" in sql
    assert "conversation_markers.state = 'active'" in sql
    assert "row_number() OVER (PARTITION BY conversation_markers.conversation_id" in sql
    assert "ORDER BY conversation_markers.updated_at DESC" in sql
    assert "marker_rank <= 200" in sql


async def test_list_conversation_markers_for_conversations_skips_query_for_empty_scope() -> None:
    db = make_postgresql_db()

    class _SessionFactoryShouldNotBeCalled:
        def __call__(self) -> None:
            raise AssertionError("empty conversation scope must not acquire a database session")

    db.async_session_factory = _SessionFactoryShouldNotBeCalled()  # type: ignore[arg-type]

    assert await ConversationMarkerStore(db).list_conversation_markers_for_conversations([], state="active") == []
