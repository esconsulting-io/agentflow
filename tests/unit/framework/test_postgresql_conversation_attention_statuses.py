from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import select

from agentflow_core.database.conversation_read_store import ConversationReadStore
from agentflow_core.database.migration_models import Conversation
from tests.utils.postgresql_helpers import compile_postgresql_sql, make_postgresql_db


class _RowsResult:
    def __init__(self, rows: list[tuple[str, str, str, datetime]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[str, str, str, datetime]]:
        return self._rows


class _CapturingSession:
    def __init__(self, rows: list[tuple[str, str, str, datetime]]) -> None:
        self.rows = rows
        self.statement = None

    async def execute(self, statement: Any) -> _RowsResult:
        self.statement = statement
        return _RowsResult(self.rows)


async def test_conversation_attention_statuses_prefers_highest_priority_visible_marker() -> None:
    db = make_postgresql_db()
    episode_started_at = datetime(2026, 7, 1, 12, 0, 0)
    session = _CapturingSession(
        [
            ("conv_priority", "needs_review", "goal", episode_started_at),
            ("conv_priority", "needs_reply", "goal", episode_started_at),
            ("conv_priority", "needs_approval", "approval", episode_started_at),
            ("conv_review", "needs_review", "goal", episode_started_at),
        ]
    )

    statuses, goal_attention_since = await ConversationReadStore(db)._conversation_attention_projection(
        session,  # type: ignore[arg-type]
        ["conv_priority", "conv_review"],
        user_id="auth0|viewer",
    )

    assert statuses == {
        "conv_priority": "needs_approval",
        "conv_review": "needs_review",
    }
    assert goal_attention_since == {"conv_review": episode_started_at}

    sql = compile_postgresql_sql(session.statement)
    assert "conversation_markers.conversation_id IN ('conv_priority', 'conv_review')" in sql
    assert "conversation_markers.state = 'active'" in sql
    assert "conversation_markers.kind IN ('needs_approval', 'needs_reply', 'needs_review')" in sql
    assert "conversation_markers.user_id = 'auth0|viewer'" in sql
    assert "conversation_markers.user_id IS NULL" in sql


async def test_conversation_attention_statuses_without_viewer_limits_to_global_markers() -> None:
    db = make_postgresql_db()
    episode_started_at = datetime(2026, 7, 1, 12, 0, 0)
    session = _CapturingSession([("conv_global", "needs_reply", "goal", episode_started_at)])

    statuses = await ConversationReadStore(db)._conversation_attention_statuses(
        session,  # type: ignore[arg-type]
        ["conv_global"],
    )

    assert statuses == {"conv_global": "needs_reply"}

    sql = compile_postgresql_sql(session.statement)
    assert "conversation_markers.user_id IS NULL" in sql
    assert "conversation_markers.user_id =" not in sql


def test_attention_status_filter_needs_reply_excludes_needs_approval() -> None:
    db = make_postgresql_db()
    stmt = select(Conversation.id).where(
        *ConversationReadStore(db)._conversation_list_filters(
            attention_status="needs_reply",
            attention_user_id="auth0|viewer",
        )
    )

    sql = compile_postgresql_sql(stmt)
    assert "conversation_markers.kind = 'needs_reply'" in sql
    assert "conversation_markers.kind = 'needs_approval'" in sql
    assert "conversation_markers.kind = 'needs_review'" not in sql
    assert sql.count("NOT (EXISTS") == 1


def test_attention_status_filter_needs_review_excludes_higher_priority_markers() -> None:
    db = make_postgresql_db()
    stmt = select(Conversation.id).where(
        *ConversationReadStore(db)._conversation_list_filters(
            attention_status="needs_review",
            attention_user_id="auth0|viewer",
        )
    )

    sql = compile_postgresql_sql(stmt)
    assert "conversation_markers.kind = 'needs_review'" in sql
    assert "conversation_markers.kind = 'needs_reply'" in sql
    assert "conversation_markers.kind = 'needs_approval'" in sql
    assert sql.count("NOT (EXISTS") == 2
