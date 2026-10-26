from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import select
from sqlalchemy.dialects import postgresql
from sqlalchemy.exc import InvalidRequestError, SQLAlchemyError

from framework.database.migration_models import (
    Attachment,
    Conversation,
    ConversationPart,
    KBDocumentModel,
    Memory,
    visible_root_message_part_filter,
)
import framework.database.postgresql as postgresql_module
from tests.fixtures.principals import canonical_test_user_id
from tests.utils.postgresql_helpers import compile_postgresql_sql, make_postgresql_db


class _EmptyScalarResult:
    def all(self) -> list[Any]:
        return []


class _EmptyMappingResult:
    def all(self) -> list[Any]:
        return []

    def one_or_none(self) -> dict[str, int] | None:
        return {
            "all_count": 0,
            "read_count": 0,
            "unread_count": 0,
            "needs_approval_count": 0,
            "needs_reply_count": 0,
            "needs_review_count": 0,
        }


class _NoAggregateRowMappingResult(_EmptyMappingResult):
    def one_or_none(self) -> None:
        return None


class _MappingResult(_EmptyMappingResult):
    def __init__(self, row: dict[str, int]) -> None:
        self._row = row

    def one_or_none(self) -> dict[str, int]:
        return self._row


class _EmptyExecuteResult:
    def scalars(self) -> _EmptyScalarResult:
        return _EmptyScalarResult()

    def mappings(self) -> _EmptyMappingResult:
        return _EmptyMappingResult()

    def scalar_one_or_none(self):
        return None

    def one(self):
        return SimpleNamespace(
            _mapping={
                "all_count": 0,
                "read_count": 0,
                "unread_count": 0,
                "needs_approval_count": 0,
                "needs_reply_count": 0,
                "needs_review_count": 0,
            }
        )


class _NoAggregateRowExecuteResult(_EmptyExecuteResult):
    def mappings(self) -> _NoAggregateRowMappingResult:
        return _NoAggregateRowMappingResult()


class _MappingExecuteResult(_EmptyExecuteResult):
    def __init__(self, row: dict[str, int]) -> None:
        self._row = row

    def mappings(self) -> _MappingResult:
        return _MappingResult(self._row)


class _CapturingSession:
    def __init__(self) -> None:
        self.statement = None
        self.statements: list[Any] = []

    async def execute(self, statement, params: Any | None = None):
        self.statement = statement
        self.statements.append((statement, params))
        return _EmptyExecuteResult()

    async def scalar(self, statement):
        self.statement = statement
        self.statements.append((statement, None))
        return 0


class _SessionContext:
    def __init__(self, session: _CapturingSession) -> None:
        self.session = session

    async def __aenter__(self) -> _CapturingSession:
        return self.session

    async def __aexit__(self, exc_type, exc, tb) -> None:
        return None


def test_visible_root_message_part_filter_matches_runtime_truthy_flags() -> None:
    stmt = select(ConversationPart.id).where(*visible_root_message_part_filter())
    sql = compile_postgresql_sql(stmt)

    assert "conversation_parts.parent_call_id IS NULL" in sql
    assert "conversation_parts.part_type IN ('user', 'agent_text')" in sql
    for flag in ("ui_hidden", "hidden", "injected"):
        assert f"LOWER(TRIM(conversation_parts.extra_metadata->>'{flag}')) IN ('true', '1', 'yes')" in sql
    assert "COALESCE(conversation_parts.extra_metadata->>'ui_hidden', 'false') <> 'true'" not in sql


def test_generated_tsvector_columns_are_deferred_from_default_orm_loads() -> None:
    for model in (ConversationPart, KBDocumentModel, Memory):
        select_list = compile_postgresql_sql(select(model)).split(" FROM ", maxsplit=1)[0]
        assert "content_tsvector" not in select_list


def test_attachment_search_visibility_is_scoped_inside_the_correlated_conversation_exists() -> None:
    db = make_postgresql_db()
    viewer_user_id = canonical_test_user_id("auth0|viewer")
    stmt = select(Attachment.id).where(
        *db._attachment_search_filters(
            query="",
            file_type=None,
            file_types=None,
            size_category=None,
            conversation_id=None,
            agent_id=None,
            viewer_user_id=viewer_user_id,
            scope_partition_key="external:account:athens",
        )
    )

    sql = compile_postgresql_sql(stmt)

    assert "attachments.conversation_id IS NOT NULL" in sql
    assert "conversations.id = attachments.conversation_id" in sql
    assert "conversations.is_active" in sql
    assert "conversations.scope_partition_key = 'external:account:athens'" in sql
    assert "conversation_grants.conversation_id = conversations.id" in sql
    assert f"conversation_grants.grantee_id = '{viewer_user_id}'" in sql
    assert "attachments.conversation_id IS NULL" in sql
    assert "attachments.extra_metadata ->> 'uploaded_by_user_id'" in sql
    assert f"= '{viewer_user_id}'" in sql


def test_attachment_search_with_empty_viewer_id_fails_closed() -> None:
    db = make_postgresql_db()
    stmt = select(Attachment.id).where(
        *db._attachment_search_filters(
            query="",
            file_type=None,
            file_types=None,
            size_category=None,
            conversation_id=None,
            agent_id=None,
            viewer_user_id="",
            scope_partition_key=None,
        )
    )

    sql = compile_postgresql_sql(stmt)

    assert "attachments.conversation_id IS NOT NULL" in sql
    assert "conversation_grants.grantee_id = ''" in sql
    assert "attachments.extra_metadata ->> 'uploaded_by_user_id') AS VARCHAR) = ''" in sql


def test_attachment_search_supports_exact_metadata_and_age_filters() -> None:
    db = make_postgresql_db()
    cutoff = datetime(2026, 1, 1, 0, 0, 0)
    stmt = select(Attachment.id).where(
        *db._attachment_search_filters(
            query="",
            file_type=None,
            file_types=None,
            size_category=None,
            conversation_id="conv-1",
            agent_id=None,
            viewer_user_id=None,
            scope_partition_key=None,
            source="report_pdf",
            content_hash="hash-1",
            uploaded_before=cutoff,
        )
    )

    sql = compile_postgresql_sql(stmt)

    assert "attachments.extra_metadata ->> 'source'" in sql
    assert "attachments.extra_metadata ->> 'content_hash'" in sql
    assert "attachments.uploaded_at < '2026-01-01 00:00:00'" in sql


@pytest.mark.asyncio
async def test_list_conversations_origin_type_filter_uses_promoted_column() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.list_conversations(origin_type="embedded_chat", exclude_origin_type="workflow_chat")

    sql = compile_postgresql_sql(session.statement)
    assert "conversations.origin_type = 'embedded_chat'" in sql
    assert "conversations.origin_type != 'workflow_chat'" in sql
    assert "extra_metadata ->> 'source'" not in sql


@pytest.mark.asyncio
async def test_list_conversations_filters_by_exact_runtime_partition() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.list_conversations(scope_partition_key="external:account:athens")

    sql = compile_postgresql_sql(session.statement)
    assert "conversations.scope_partition_key = 'external:account:athens'" in sql


@pytest.mark.asyncio
async def test_list_conversations_can_include_multiple_origin_types() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.list_conversations(origin_type="user_chat,workflow_chat")

    sql = compile_postgresql_sql(session.statement)
    assert "conversations.origin_type IN ('user_chat', 'workflow_chat')" in sql


@pytest.mark.asyncio
async def test_list_conversations_filters_by_metadata_key() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.list_conversations(origin_type="agent_lab", metadata_key="agent_lab")

    sql = compile_postgresql_sql(session.statement)
    assert "conversations.origin_type = 'agent_lab'" in sql
    assert "conversations.extra_metadata ? 'agent_lab'" in sql


@pytest.mark.asyncio
async def test_list_conversations_filters_by_metadata_containment() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.list_conversations(
        origin_type="agent_lab",
        metadata_contains={"agent_lab": {"record_type": "session"}},
    )

    compiled = session.statement.compile(dialect=postgresql.dialect())
    sql = str(compiled)
    assert "conversations.origin_type =" in sql
    assert "conversations.extra_metadata @> " in sql
    assert "agent_lab" in compiled.params.values()
    assert {"agent_lab": {"record_type": "session"}} in compiled.params.values()


@pytest.mark.asyncio
async def test_list_and_count_conversations_share_admin_review_filters() -> None:
    db = make_postgresql_db()
    owner_user_id = canonical_test_user_id("auth0|owner")
    list_session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(list_session)  # type: ignore[assignment]

    await db.list_conversations(
        owner_user_id=owner_user_id,
        agent_id="agent_review",
        feedback="positive",
    )

    list_sql = compile_postgresql_sql(list_session.statement)
    assert "conversations.owner_user_id =" in list_sql
    assert "conversations.agent_id = 'agent_review'" in list_sql
    assert "conversation_parts.feedback = 'thumbs_up'" in list_sql
    assert "ORDER BY conversations.updated_at DESC, conversations.id DESC" in list_sql

    count_session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(count_session)  # type: ignore[assignment]
    await db.count_conversations(
        owner_user_id=owner_user_id,
        agent_id="agent_review",
        feedback="positive",
    )

    count_sql = compile_postgresql_sql(count_session.statement)
    assert "conversations.owner_user_id =" in count_sql
    assert "conversations.agent_id = 'agent_review'" in count_sql
    assert "conversation_parts.feedback = 'thumbs_up'" in count_sql


@pytest.mark.parametrize(
    ("feedback", "expected", "unexpected"),
    [
        pytest.param("positive", "conversation_parts.feedback = 'thumbs_up'", "thumbs_down", id="positive"),
        pytest.param("negative", "conversation_parts.feedback = 'thumbs_down'", "thumbs_up", id="negative"),
        pytest.param("none", "conversation_parts.feedback = 'thumbs_up'", "", id="none"),
    ],
)
def test_conversation_feedback_filter_has_expected_existence_semantics(
    feedback: str,
    expected: str,
    unexpected: str,
) -> None:
    db = make_postgresql_db()
    stmt = select(Conversation.id).where(*db._conversation_list_filters(feedback=feedback))
    sql = compile_postgresql_sql(stmt)

    assert expected in sql
    if feedback == "none":
        assert "conversation_parts.feedback NOT IN" not in sql
        assert sql.count("conversation_parts.feedback = 'thumbs_up'") == 1
        assert sql.count("conversation_parts.feedback = 'thumbs_down'") == 1
    else:
        assert unexpected not in sql


@pytest.mark.asyncio
async def test_list_conversations_can_exclude_multiple_origin_types() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.list_conversations(exclude_origin_type="embedded_chat,system_chat")

    sql = compile_postgresql_sql(session.statement)
    assert "conversations.origin_type NOT IN ('embedded_chat', 'system_chat')" in sql


@pytest.mark.asyncio
async def test_list_conversations_rejects_non_canonical_excluded_origin_types() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    with pytest.raises(ValueError, match="exclude_origin_type"):
        await db.list_conversations(exclude_origin_type="embedded_chat, system_chat")


@pytest.mark.asyncio
async def test_list_conversations_filters_by_exact_viewer_access_level() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.list_conversations(user_id="auth0|alice", access_level="viewer")

    sql = compile_postgresql_sql(session.statement)
    assert "max(CASE" in sql
    assert "conversation_grants.access_level = 'viewer'" in sql
    assert "conversation_grants.access_level = 'editor'" in sql
    assert "conversation_grants.access_level = 'owner'" in sql
    assert "conversation_grants.grantee_id = 'auth0|alice'" in sql
    assert "= 0" in sql


@pytest.mark.asyncio
async def test_list_conversations_rejects_distinct_attention_and_viewer_users() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    with pytest.raises(ValueError, match="attention_user_id and viewer_user_id to match"):
        await db.list_conversations(
            user_id="auth0|viewer",
            attention_status="needs_review",
            attention_user_id="auth0|reviewer",
            access_level="viewer",
            viewer_user_id="auth0|viewer",
        )

    assert session.statement is None


def test_conversation_access_level_filter_rejects_unknown_levels() -> None:
    db = make_postgresql_db()

    with pytest.raises(ValueError, match="Unsupported conversation access level"):
        db._conversation_access_level_filter_clause(user_id="auth0|alice", access_level="admin")


def test_conversation_read_filter_helpers_compile_to_sql_clauses() -> None:
    db = make_postgresql_db()

    stmt = select(Conversation.id).where(
        db._conversation_access_level_filter_clause(user_id="auth0|alice", access_level="viewer"),
        db._conversation_unread_filter_clause(user_id="auth0|alice", unread=True),
    )

    sql = compile_postgresql_sql(stmt)
    assert "conversation_grants.access_level = 'viewer'" in sql
    assert "conversation_user_state.last_read_at" in sql
    assert "NotImplemented" not in sql


@pytest.mark.asyncio
async def test_list_conversations_filters_by_unread_state() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.list_conversations(user_id="auth0|alice", unread=True)

    sql = compile_postgresql_sql(session.statement)
    assert "conversation_user_state.last_read_at" in sql
    assert "conversation_user_state.user_id = 'auth0|alice'" in sql
    assert ") IS NULL OR conversations.last_message_at IS NOT NULL" in sql
    assert "conversations.last_message_at IS NOT NULL" in sql
    assert "< conversations.last_message_at" in sql
    assert "conversations.last_message_at IS NULL" in sql
    assert "< conversations.updated_at" in sql


@pytest.mark.asyncio
async def test_count_conversation_inbox_uses_single_conditional_aggregate() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.count_conversation_inbox(
        user_id="auth0|alice",
        origin_type="user_chat,workflow_chat",
        exclude_origin_type="system_chat",
        attention_user_id="auth0|alice",
        access_level="viewer",
        viewer_user_id="auth0|alice",
    )

    assert len(session.statements) == 1
    sql = compile_postgresql_sql(session.statement)
    assert "count(*) FILTER (WHERE" in sql
    assert "conversation_user_state.last_read_at" in sql
    assert "conversations.origin_type IN ('user_chat', 'workflow_chat')" in sql
    assert "conversations.origin_type != 'system_chat'" in sql
    assert "conversation_grants.access_level = 'viewer'" in sql
    assert "conversation_grants.grantee_id = 'auth0|alice'" in sql
    assert "conversation_markers.kind = 'needs_approval'" in sql
    assert "conversation_markers.kind = 'needs_reply'" in sql
    assert "conversation_markers.kind = 'needs_review'" in sql
    assert "NOT (EXISTS" in sql


@pytest.mark.asyncio
async def test_count_conversation_inbox_maps_every_conditional_aggregate_bucket() -> None:
    class BucketSession(_CapturingSession):
        async def execute(self, statement, params: Any | None = None):
            self.statement = statement
            self.statements.append((statement, params))
            return _MappingExecuteResult(
                {
                    "all_count": 9,
                    "read_count": 4,
                    "unread_count": 5,
                    "needs_approval_count": 2,
                    "needs_reply_count": 3,
                    "needs_review_count": 1,
                }
            )

    db = make_postgresql_db()
    session = BucketSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    result = await db.count_conversation_inbox(
        user_id="auth0|alice",
        attention_user_id="auth0|alice",
        viewer_user_id="auth0|alice",
    )

    assert result == {
        "all": 9,
        "read": 4,
        "unread": 5,
        "needs_approval": 2,
        "needs_reply": 3,
        "needs_review": 1,
    }
    select_clause = compile_postgresql_sql(session.statement).split("FROM conversations", maxsplit=1)[0]
    assert "count(*) AS all_count" in select_clause
    assert select_clause.count("count(*) FILTER (WHERE") == 5
    for alias in (
        "read_count",
        "unread_count",
        "needs_approval_count",
        "needs_reply_count",
        "needs_review_count",
    ):
        assert f" AS {alias}" in select_clause


@pytest.mark.asyncio
async def test_count_conversation_inbox_applies_unread_filter_to_base_scope() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.count_conversation_inbox(
        user_id="auth0|alice",
        viewer_user_id="auth0|alice",
        unread=True,
    )

    sql = compile_postgresql_sql(session.statement)
    where_clause = sql.rsplit("FROM conversations \nWHERE", 1)[1]
    assert "conversation_user_state.last_read_at" in where_clause
    assert "conversations.last_message_at" in where_clause


@pytest.mark.asyncio
async def test_count_conversation_inbox_logs_when_aggregate_query_returns_no_row(monkeypatch) -> None:
    class NoAggregateRowSession(_CapturingSession):
        async def execute(self, statement, params: Any | None = None):
            self.statement = statement
            self.statements.append((statement, params))
            return _NoAggregateRowExecuteResult()

    db = make_postgresql_db()
    session = NoAggregateRowSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]
    log_error = Mock()
    monkeypatch.setattr(postgresql_module.logger, "error", log_error)

    with pytest.raises(InvalidRequestError, match="conversation inbox count query returned no row"):
        await db.count_conversation_inbox(user_id="auth0|alice", viewer_user_id="auth0|alice")

    log_error.assert_called_once()
    _, kwargs = log_error.call_args
    assert kwargs["event"] == "conversation.count_inbox.failed"
    assert kwargs["data"]["user_id"] == "auth0|alice"
    assert kwargs["data"]["error"] == "conversation inbox count query returned no row"


@pytest.mark.asyncio
async def test_count_conversation_inbox_rejects_distinct_attention_and_viewer_users() -> None:
    db = make_postgresql_db()

    with pytest.raises(ValueError, match="attention_user_id and viewer_user_id to match"):
        await db.count_conversation_inbox(
            user_id="auth0|viewer",
            attention_user_id="auth0|reviewer",
            viewer_user_id="auth0|viewer",
        )


@pytest.mark.asyncio
async def test_count_conversation_inbox_requires_user_scope_or_explicit_tenant_scope() -> None:
    db = make_postgresql_db()

    with pytest.raises(ValueError, match="tenant scope is explicit"):
        await db.count_conversation_inbox(viewer_user_id="auth0|alice")

    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.count_conversation_inbox(viewer_user_id="auth0|alice", allow_tenant_scope=True)

    assert len(session.statements) == 1


@pytest.mark.asyncio
async def test_count_conversation_inbox_logs_sqlalchemy_errors(monkeypatch) -> None:
    class FailingSession(_CapturingSession):
        async def execute(self, statement, params: Any | None = None):
            self.statement = statement
            self.statements.append((statement, params))
            raise SQLAlchemyError("boom")

    db = make_postgresql_db()
    session = FailingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]
    log_error = Mock()
    monkeypatch.setattr(postgresql_module.logger, "error", log_error)

    with pytest.raises(SQLAlchemyError):
        await db.count_conversation_inbox(user_id="auth0|alice", viewer_user_id="auth0|alice")

    log_error.assert_called_once()
    _, kwargs = log_error.call_args
    assert kwargs["event"] == "conversation.count_inbox.failed"
    assert kwargs["data"]["user_id"] == "auth0|alice"
    assert kwargs["data"]["viewer_user_id"] == "auth0|alice"
    assert kwargs["data"]["error"] == "boom"


@pytest.mark.asyncio
async def test_list_conversations_filters_by_context_ref() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.list_conversations(
        context_ref_filter={
            "ref_system": "syncly",
            "ref_type": "journey",
            "ref_id": "journey-123",
            "relationship": "workflow",
        }
    )

    sql = compile_postgresql_sql(session.statement)
    assert "EXISTS" in sql
    assert "conversation_context_refs.ref_system = 'syncly'" in sql
    assert "conversation_context_refs.ref_type = 'journey'" in sql
    assert "conversation_context_refs.ref_id = 'journey-123'" in sql
    assert "conversation_context_refs.relationship = 'workflow'" in sql


@pytest.mark.asyncio
async def test_search_conversations_filters_to_visible_flat_messages() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.search_conversations("renewal", user_id="auth0|user_test", exclude_origin_type="system_chat")

    # Two statements run: the FTS rank query (raw SQL) and the final
    # Conversation SELECT (SQLAlchemy ORM). Both must apply the same scope
    # and visibility filters so a sub-agent can't accidentally surface
    # another agent's history or hidden/injected parts. The FTS rank step
    # also enforces ``c.is_active`` and the origin-type exclude list directly so
    # ranked rows never include conversations the wrapping SELECT would
    # filter out (defense-in-depth + correctness when ranked rows are
    # consumed without a wrapping SELECT, as the recall path does on miss).
    rendered = [
        compile_postgresql_sql(stmt) if hasattr(stmt, "compile") else str(stmt) for stmt, _ in session.statements
    ]
    fts_stmt, fts_params = next((stmt, params) for stmt, params in session.statements if "ts_rank" in str(stmt))
    fts_sql = str(fts_stmt)
    final_sql = rendered[-1]

    assert "content_tsvector" in fts_sql
    assert "plainto_tsquery('english'" in fts_sql
    assert "cp.parent_call_id IS NULL" in fts_sql
    for flag in ("ui_hidden", "hidden", "injected"):
        assert f"LOWER(TRIM(cp.extra_metadata->>'{flag}')) IN ('true', '1', 'yes')" in fts_sql
    assert "COALESCE(cp.extra_metadata->>'ui_hidden', 'false') <> 'true'" not in fts_sql
    assert "c.is_active = TRUE" in fts_sql
    assert "c.origin_type" in fts_sql
    assert "cg.grantee_type = 'tenant' AND cg.grantee_id = '*'" in fts_sql
    assert fts_params["excluded_origin_types"] == ["system_chat"]

    assert "conversations.origin_type != 'system_chat'" in final_sql


@pytest.mark.asyncio
async def test_search_conversations_pushes_limit_into_fts_query() -> None:
    """FTS rank query must cap rows in SQL so common-term queries don't
    materialize one row per matching conversation before the caller trims."""
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.search_conversations("renewal", user_id="auth0|user_test", limit=20)

    fts_statement, fts_params = next((stmt, params) for stmt, params in session.statements if "ts_rank" in str(stmt))
    assert "LIMIT :limit" in str(fts_statement)
    # ``search_conversations`` overfetches 2x to give the in-Python merge with
    # title-only matches some slack before truncating to ``limit``.
    assert fts_params["limit"] == 40


@pytest.mark.asyncio
async def test_search_conversations_for_recall_pushes_limit_into_fts_query() -> None:
    """Recall path passes its own ``limit`` directly — no overfetch needed
    because there is no title-fallback merge to make room for."""
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.search_conversations_for_recall(
        "renewal", user_id="auth0|user_test", agent_id="MainAgent", limit=7, min_score=0.05
    )

    fts_statement, fts_params = next((stmt, params) for stmt, params in session.statements if "ts_rank" in str(stmt))
    assert "LIMIT :limit" in str(fts_statement)
    assert fts_params["limit"] == 7


@pytest.mark.asyncio
async def test_search_conversations_for_recall_filters_current_conversation_and_date_window() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]
    started_after = datetime(2026, 7, 1)
    started_before = datetime(2026, 8, 1)

    await db.search_conversations_for_recall(
        "renewal",
        user_id="auth0|user_test",
        agent_id="MainAgent",
        exclude_conversation_id="conv-current",
        started_after=started_after,
        started_before=started_before,
    )

    fts_statement, fts_params = next((stmt, params) for stmt, params in session.statements if "ts_rank" in str(stmt))
    sql = str(fts_statement)
    assert "c.id != :exclude_conversation_id" in sql
    assert "cp.started_at >= :started_after" in sql
    assert "cp.started_at < :started_before" in sql
    assert fts_params["exclude_conversation_id"] == "conv-current"
    assert fts_params["started_after"] == started_after
    assert fts_params["started_before"] == started_before


@pytest.mark.asyncio
async def test_exact_current_recall_searches_tool_payloads_and_can_scope_to_a_sub_agent() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.search_conversations_for_recall(
        "renewal",
        user_id="auth0|user_test",
        agent_id=None,
        conversation_id="conv-current",
        parent_call_id="sub-agent-call",
    )

    statement, params = next((stmt, params) for stmt, params in session.statements if "ts_rank" in str(stmt))
    sql = str(statement)
    assert "concat_ws(' ', cp.content, cp.input_data::text, cp.output_data::text)" in sql
    assert "cp.parent_call_id = :parent_call_id" in sql
    assert "DISTINCT ON (cp.conversation_id)" not in sql
    assert "ORDER BY score DESC, cp.seq ASC" in sql
    assert {"user", "agent_text", "tool_request", "tool_response", "sub_agent_request", "sub_agent_response"} == set(
        params["current_part_types"]
    )
    assert params["parent_call_id"] == "sub-agent-call"


@pytest.mark.asyncio
async def test_fts_rank_excludes_inactive_and_filtered_origin_types_at_rank_step() -> None:
    """Conversation-level visibility (``is_active``, ``exclude_origin_type``) must
    be enforced inside the FTS rank SQL so ranked rows can never include a
    soft-deleted conversation or a source the caller explicitly excluded.

    The wrapping ``Conversation`` SELECT also re-filters via
    ``_conversation_list_filters`` for defense-in-depth, but the recall
    path returns the rank rows directly via ``anchor_seq`` lookup — so a
    rank step missing these filters would surface inactive / day-at-a-glance
    conversations to the recall tool layer."""
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.search_conversations_for_recall(
        "renewal",
        user_id="auth0|user_test",
        agent_id="MainAgent",
        limit=5,
        exclude_origin_type="system_chat",
        scope_partition_key="external:account:athens",
    )

    fts_statement, fts_params = next((stmt, params) for stmt, params in session.statements if "ts_rank" in str(stmt))
    fts_sql = str(fts_statement)

    assert "c.is_active = TRUE" in fts_sql
    assert "c.origin_type" in fts_sql
    assert ":excluded_origin_types" in fts_sql
    assert "c.scope_partition_key = :scope_partition_key" in fts_sql
    assert fts_params["excluded_origin_types"] == ["system_chat"]
    assert fts_params["scope_partition_key"] == "external:account:athens"


@pytest.mark.asyncio
async def test_fts_rank_accepts_multiple_excluded_origin_types() -> None:
    """``exclude_origin_type`` is split on commas the same way
    ``_conversation_list_filters`` splits it, so the recall path can pass
    multiple sources in a single string."""
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.search_conversations_for_recall(
        "renewal",
        user_id="auth0|user_test",
        agent_id="MainAgent",
        limit=5,
        exclude_origin_type="system_chat, embedded_chat",
    )

    _, fts_params = next((stmt, params) for stmt, params in session.statements if "ts_rank" in str(stmt))
    assert fts_params["excluded_origin_types"] == ["system_chat", "embedded_chat"]


@pytest.mark.asyncio
async def test_fts_rank_treats_empty_exclude_origin_type_as_no_filter() -> None:
    """An empty / whitespace-only ``exclude_origin_type`` must bind ``None`` so
    the SQL guard short-circuits — otherwise we'd send an empty array and
    no rows would ever match."""
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.search_conversations_for_recall(
        "renewal",
        user_id="auth0|user_test",
        agent_id="MainAgent",
        limit=5,
        exclude_origin_type="   ,  ",
    )

    _, fts_params = next((stmt, params) for stmt, params in session.statements if "ts_rank" in str(stmt))
    assert fts_params["excluded_origin_types"] is None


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


def _conversation_row(conversation_id: str, *, updated_at: datetime, title: str = "chat") -> SimpleNamespace:
    return SimpleNamespace(
        id=conversation_id,
        owner_user_id="auth0|user_test",
        title=title,
        agent_id="agent_1",
        extra_metadata={},
        origin_type="user_chat",
        origin_id=None,
        origin_metadata=None,
        last_message_at=None,
        created_at=updated_at,
        updated_at=updated_at,
        is_active=True,
        replay_version=0,
    )


class _ScalarResult:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def all(self) -> list[Any]:
        return self._items


class _ExecuteResult:
    def __init__(self, items: list[Any]) -> None:
        self._items = items

    def scalars(self) -> _ScalarResult:
        return _ScalarResult(self._items)


class _ProgrammableSession:
    """Returns canned scalar results in order — one per session.execute call."""

    def __init__(self, returns: list[list[Any]]) -> None:
        self._returns = list(returns)

    async def execute(self, statement, params: Any | None = None):  # noqa: ARG002
        if not self._returns:
            return _ExecuteResult([])
        return _ExecuteResult(self._returns.pop(0))


@pytest.mark.asyncio
async def test_search_conversations_returns_high_score_over_recent_low_score() -> None:
    """Regression: a high FTS score with an OLD ``updated_at`` must beat a low
    FTS score with a NEW ``updated_at`` when ``limit=1``.

    The pre-fix SQL ``ORDER BY updated_at DESC LIMIT limit*2`` would silently
    evict the high-score-but-old row before the Python sort ever saw it.
    """
    now = datetime(2026, 5, 1, 12, 0, 0)
    conv_old_high = _conversation_row("conv_old_high", updated_at=now - timedelta(days=30))
    conv_new_low = _conversation_row("conv_new_low", updated_at=now)

    db = make_postgresql_db()
    # FTS rank: A wins on score even though it's older.
    db._fts_rank_conversation_parts = AsyncMock(  # type: ignore[method-assign]
        return_value=[
            {"conversation_id": "conv_old_high", "anchor_seq": 11, "score": 0.95},
            {"conversation_id": "conv_new_low", "anchor_seq": 22, "score": 0.10},
        ]
    )
    # Make ``_list_conversation_data_with_run_flags`` a no-op pass-through so
    # we can inspect the ordering decided by ``search_conversations``.
    db._list_conversation_data_with_run_flags = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda _session, conversations, **_kwargs: [
            SimpleNamespace(id=c.id, updated_at=c.updated_at) for c in conversations
        ]
    )

    # First (and only) session.execute is the in-set hydrate for the ranked
    # ids — return them in arbitrary order; ``search_conversations`` must
    # re-order by score, not by SQL row order.
    session = _ProgrammableSession([[conv_new_low, conv_old_high]])
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    result = await db.search_conversations("renewal", limit=1, user_id="auth0|user_test")

    assert len(result) == 1
    assert result[0].id == "conv_old_high", "high FTS score must beat a more-recent low-score row"


@pytest.mark.asyncio
async def test_search_conversations_does_not_cap_ranked_pool_by_recency() -> None:
    """A more-detailed version of the regression covering ``limit=2`` over a
    larger ranked pool: every high-scoring row passes scope, so the result
    must be score-ordered without recency-based eviction.
    """
    now = datetime(2026, 5, 1, 12, 0, 0)
    # Three rows: best-score is the oldest; second-best is mid-age; lowest
    # is newest. With ``limit=2`` we expect best-score + second-best, NOT
    # second-best + newest.
    best_old = _conversation_row("conv_best_old", updated_at=now - timedelta(days=90))
    mid = _conversation_row("conv_mid", updated_at=now - timedelta(days=30))
    worst_new = _conversation_row("conv_worst_new", updated_at=now)

    db = make_postgresql_db()
    db._fts_rank_conversation_parts = AsyncMock(  # type: ignore[method-assign]
        return_value=[
            {"conversation_id": "conv_best_old", "anchor_seq": 1, "score": 0.90},
            {"conversation_id": "conv_mid", "anchor_seq": 2, "score": 0.50},
            {"conversation_id": "conv_worst_new", "anchor_seq": 3, "score": 0.05},
        ]
    )
    db._list_conversation_data_with_run_flags = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda _session, conversations, **_kwargs: [
            SimpleNamespace(id=c.id, updated_at=c.updated_at) for c in conversations
        ]
    )
    # Return the hydrate query rows in updated_at-DESC order — i.e. the same
    # order the pre-fix SQL would have produced when it pre-LIMITed by
    # recency. The new logic must NOT rely on this ordering.
    session = _ProgrammableSession([[worst_new, mid, best_old]])
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    result = await db.search_conversations("renewal", limit=2, user_id="auth0|user_test")

    assert [conv.id for conv in result] == ["conv_best_old", "conv_mid"]


@pytest.mark.asyncio
async def test_search_conversations_title_fallback_excludes_already_displayed() -> None:
    """A conversation that BOTH FTS-ranks (passes scope so it lands in
    ``ordered``) AND matches the title ILIKE must appear EXACTLY ONCE — the
    title fallback runs as a SQL query in the same session and the dedup
    happens via ``Conversation.id.notin_(ordered_ids)``.
    """
    now = datetime(2026, 5, 1, 12, 0, 0)
    both_match = _conversation_row("conv_both", updated_at=now, title="renewal notes")

    db = make_postgresql_db()
    db._fts_rank_conversation_parts = AsyncMock(  # type: ignore[method-assign]
        return_value=[{"conversation_id": "conv_both", "anchor_seq": 7, "score": 0.80}],
    )
    db._list_conversation_data_with_run_flags = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda _session, conversations, **_kwargs: [
            SimpleNamespace(id=c.id, updated_at=c.updated_at) for c in conversations
        ]
    )

    captured_title_stmt: list[Any] = []

    class _CapturingTitleSession:
        """Hydrate returns the row; title fallback captures its statement and
        returns an empty result (simulating PG correctly excluding ``conv_both``)."""

        def __init__(self) -> None:
            self._calls = 0

        async def execute(self, statement, params: Any | None = None):  # noqa: ARG002
            self._calls += 1
            if self._calls == 1:
                return _ExecuteResult([both_match])
            captured_title_stmt.append(statement)
            return _ExecuteResult([])

    session = _CapturingTitleSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment, return-value]

    result = await db.search_conversations("renewal", limit=5, user_id="auth0|user_test")

    assert [conv.id for conv in result] == ["conv_both"], "conv_both must appear exactly once"
    assert len(captured_title_stmt) == 1, "title fallback must run when ordered < limit"
    title_sql = compile_postgresql_sql(captured_title_stmt[0])
    assert "conv_both" in title_sql, "title fallback must exclude the already-displayed id"
    assert "NOT IN" in title_sql, "exclusion is via SQL NOT IN, not Python filtering"


@pytest.mark.asyncio
async def test_search_conversations_title_fallback_can_recover_scope_filtered_fts_row() -> None:
    """A conversation that FTS-ranked but was rejected by scope at hydration
    is NOT in ``ordered`` — so it must NOT be excluded from the title
    fallback. The wrapping title query re-applies ``scope_filters`` anyway,
    so the row is dropped if-and-only-if scope rejects it both times.

    This test simulates the case where the FTS rank step and
    ``_conversation_list_filters`` legitimately disagree (an extreme defense-
    in-depth scenario): the conversation must still be reachable via the
    title path if title scope-filters accept it.
    """
    now = datetime(2026, 5, 1, 12, 0, 0)
    title_recovered = _conversation_row("conv_recovered", updated_at=now, title="renewal docs")

    db = make_postgresql_db()
    # FTS ranks the row, but the hydrate query returns no row — i.e. scope
    # rejected it at hydration time.
    db._fts_rank_conversation_parts = AsyncMock(  # type: ignore[method-assign]
        return_value=[{"conversation_id": "conv_recovered", "anchor_seq": 1, "score": 0.50}],
    )
    db._list_conversation_data_with_run_flags = AsyncMock(  # type: ignore[method-assign]
        side_effect=lambda _session, conversations, **_kwargs: [
            SimpleNamespace(id=c.id, updated_at=c.updated_at) for c in conversations
        ]
    )

    captured_title_stmt: list[Any] = []

    class _RecoverySession:
        def __init__(self) -> None:
            self._calls = 0

        async def execute(self, statement, params: Any | None = None):  # noqa: ARG002
            self._calls += 1
            if self._calls == 1:
                # Hydrate of ranked ids — scope dropped it.
                return _ExecuteResult([])
            captured_title_stmt.append(statement)
            # Title fallback path accepts it.
            return _ExecuteResult([title_recovered])

    session = _RecoverySession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment, return-value]

    result = await db.search_conversations("renewal", limit=5, user_id="auth0|user_test")

    assert [conv.id for conv in result] == ["conv_recovered"], (
        "scope-filtered FTS row must come back through title fallback when title path accepts it"
    )
    title_sql = compile_postgresql_sql(captured_title_stmt[0])
    # The exclusion list is the displayed ids (``ordered``), not the raw FTS
    # ids — so the recovered conversation must NOT be in any NOT IN clause.
    assert "conv_recovered" not in title_sql or "NOT IN" not in title_sql, (
        "title fallback must not exclude an FTS-ranked row that scope dropped at hydration"
    )


@pytest.mark.asyncio
async def test_fts_rank_pushes_limit_into_sql_for_spa_search() -> None:
    """Regression: ``search_conversations`` must bind a SQL-side ``LIMIT`` on
    the FTS rank step so a common-term query against a corpus with many
    matching conversations doesn't materialise one row per match in Python
    before truncating. The SPA search caller overfetches 2x to leave room
    for the in-Python merge with the title-only fallback.
    """
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.search_conversations("renewal", limit=20, user_id="auth0|user_test")

    fts_stmt, fts_params = next((stmt, params) for stmt, params in session.statements if "ts_rank" in str(stmt))
    fts_sql = str(fts_stmt)

    assert "LIMIT :limit" in fts_sql, "FTS rank SQL must apply a SQL-side LIMIT"
    assert fts_params["limit"] == 40, "search_conversations overfetches 2x (limit=20 → 40) for title-fallback merge"


@pytest.mark.asyncio
async def test_fts_rank_pushes_limit_into_sql_for_recall() -> None:
    """The recall path has no title fallback, so it passes the caller's
    ``limit`` directly — no 2x overfetch needed.
    """
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.search_conversations_for_recall(
        "renewal",
        user_id="auth0|user_test",
        agent_id="MainAgent",
        limit=5,
    )

    fts_stmt, fts_params = next((stmt, params) for stmt, params in session.statements if "ts_rank" in str(stmt))
    fts_sql = str(fts_stmt)

    assert "LIMIT :limit" in fts_sql
    assert fts_params["limit"] == 5, "recall path passes caller's limit directly (no title fallback to make room for)"


@pytest.mark.asyncio
async def test_fts_rank_rejects_whitespace_user_id() -> None:
    """Scope filters are structured IDs; callers must pass exact values."""
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    with pytest.raises(ValueError, match="user_id cannot include leading or trailing whitespace"):
        await db.search_conversations("renewal", user_id="   ")


@pytest.mark.asyncio
async def test_fts_rank_rejects_empty_agent_id() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    with pytest.raises(ValueError, match="agent_id must be a non-empty string when provided"):
        await db.search_conversations("renewal", user_id="auth0|user_test", agent_id="")


@pytest.mark.asyncio
async def test_fts_rank_for_recall_rejects_whitespace_agent_id() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    with pytest.raises(ValueError, match="agent_id cannot include leading or trailing whitespace"):
        await db.search_conversations_for_recall(
            "renewal",
            user_id="auth0|user_test",
            agent_id="   ",
            limit=5,
        )


@pytest.mark.asyncio
async def test_recall_requires_user_scope_even_for_an_exact_conversation() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    with pytest.raises(ValueError, match="requires user_id"):
        await db.search_conversations_for_recall(
            "renewal",
            user_id=None,  # type: ignore[arg-type]
            agent_id=None,
            conversation_id="conv_test",
        )


@pytest.mark.asyncio
async def test_recall_requires_one_unambiguous_conversation_scope() -> None:
    db = make_postgresql_db()

    with pytest.raises(ValueError, match="exactly one"):
        await db.search_conversations_for_recall(
            "renewal",
            user_id="auth0|user_test",
            agent_id="MainAgent",
            conversation_id="conv_test",
        )

    with pytest.raises(ValueError, match="cannot be combined"):
        await db.search_conversations_for_recall(
            "renewal",
            user_id="auth0|user_test",
            agent_id=None,
            conversation_id="conv_test",
            exclude_conversation_id="conv_other",
        )


@pytest.mark.asyncio
async def test_current_conversation_window_is_bounded_on_both_sides_of_anchor() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.get_conversation_parts_around_seq("conv_test", 40, radius=5)

    assert len(session.statements) == 2
    before_sql = compile_postgresql_sql(session.statements[0][0])
    after_sql = compile_postgresql_sql(session.statements[1][0])
    assert "conversation_parts.seq <= 40" in before_sql
    assert "LIMIT 6" in before_sql
    assert "conversation_parts.seq > 40" in after_sql
    assert "LIMIT 5" in after_sql
    for flag in ("ui_hidden", "hidden", "injected"):
        assert f"LOWER(TRIM(conversation_parts.extra_metadata->>'{flag}')) IN ('true', '1', 'yes')" in before_sql
        assert f"LOWER(TRIM(conversation_parts.extra_metadata->>'{flag}')) IN ('true', '1', 'yes')" in after_sql


@pytest.mark.asyncio
async def test_current_conversation_window_can_scope_to_one_sub_agent_execution() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    await db.get_conversation_parts_around_seq(
        "conv_test",
        40,
        radius=5,
        parent_call_id="sub_agent_call_1",
    )

    for statement, _params in session.statements:
        sql = compile_postgresql_sql(statement)
        assert "conversation_parts.parent_call_id = 'sub_agent_call_1'" in sql


@pytest.mark.asyncio
async def test_latest_root_user_part_before_seq_is_targeted_and_bounded() -> None:
    db = make_postgresql_db()
    session = _CapturingSession()
    db._async_session_factory = lambda: _SessionContext(session)  # type: ignore[assignment]

    result = await db.get_latest_root_user_part_before_seq("conv_test", 40)

    assert result is None
    sql = compile_postgresql_sql(session.statements[0][0])
    assert "conversation_parts.conversation_id = 'conv_test'" in sql
    assert "conversation_parts.seq < 40" in sql
    assert "conversation_parts.parent_call_id IS NULL" in sql
    assert "conversation_parts.part_type = 'user'" in sql
    assert "LIMIT 1" in sql
