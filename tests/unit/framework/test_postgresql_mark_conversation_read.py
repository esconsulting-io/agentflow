"""Unit tests for ConversationGrantStore.mark_conversation_read.

Read state now lives in ``conversation_user_state`` and is gated by
conversation grants. These tests pin that storage/access contract at the SQL
boundary.
"""

from __future__ import annotations

from datetime import datetime

from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from tests.utils.postgresql_helpers import make_postgresql_db


class _FakeExecuteResult:
    def __init__(self, *, scalar=None):
        self._scalar = scalar

    def scalar_one_or_none(self):
        return self._scalar


class _Transaction:
    """``session.begin()``: commits on a clean exit, as the real transaction does."""

    def __init__(self, session) -> None:
        self._session = session

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        if exc_type is None:
            await self._session.commit()
        return False


class _FakeSession:
    def __init__(self, captured: dict[str, object], *, access_conversation_id=None) -> None:
        self._captured = captured
        self._access_conversation_id = access_conversation_id

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt, params=None):
        self._captured.setdefault("execute_calls", []).append({"stmt": stmt, "params": params})
        if "access_stmt" not in self._captured:
            self._captured["access_stmt"] = stmt
            return _FakeExecuteResult(scalar=self._access_conversation_id)
        else:
            self._captured["state_upsert_stmt"] = stmt
        return _FakeExecuteResult()

    async def commit(self):
        self._captured["committed"] = True

    def begin(self):
        return _Transaction(self)


class _FakeSessionFactory:
    def __init__(self, captured: dict[str, object], *, access_conversation_id=None) -> None:
        self._captured = captured
        self._access_conversation_id = access_conversation_id

    def __call__(self):
        return _FakeSession(self._captured, access_conversation_id=self._access_conversation_id)


async def test_mark_conversation_read_returns_stamped_timestamp():
    captured: dict[str, object] = {}
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(captured, access_conversation_id="conv_1")

    result = await ConversationGrantStore(db).mark_conversation_read("conv_1", "auth0|user_a")

    assert isinstance(result, datetime)
    assert captured["committed"] is True
    access_sql = str(captured["access_stmt"].compile(compile_kwargs={"literal_binds": True}))
    assert "conversations.id = 'conv_1'" in access_sql
    assert "conversations.scope_partition_key IS NOT DISTINCT FROM NULL" in access_sql
    assert "conversation_grants" in access_sql
    assert "auth0|user_a" in access_sql

    state_sql = str(captured["state_upsert_stmt"])
    assert "INSERT INTO conversation_user_state" in state_sql
    assert "ON CONFLICT" in state_sql
    compiled_params = captured["state_upsert_stmt"].compile().params
    assert compiled_params["conversation_id"] == "conv_1"
    assert compiled_params["user_id"] == "auth0|user_a"
    assert isinstance(compiled_params["last_read_at"], datetime)


async def test_mark_conversation_read_returns_none_when_no_row_matches():
    captured: dict[str, object] = {}
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(captured, access_conversation_id=None)

    result = await ConversationGrantStore(db).mark_conversation_read("conv_missing", "auth0|user_b")

    assert result is None
    # Even on miss we still commit (the txn is a no-op but we don't want
    # to leave a transaction open on this connection).
    assert captured["committed"] is True
    assert "state_upsert_stmt" not in captured


async def test_mark_conversation_read_sql_scopes_to_viewer_grants():
    """Pin the SQL: must check a viewer-or-better user/tenant grant."""
    captured: dict[str, object] = {}
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(captured, access_conversation_id=None)

    await ConversationGrantStore(db).mark_conversation_read("conv_test", "auth0|viewer")

    stmt = captured["access_stmt"]
    sql = str(stmt)
    assert "conversation_grants" in sql
    assert "conversation_grants.access_level IN" in sql
    assert "conversation_grants.grantee_type = :grantee_type_1" in sql
    assert "conversation_grants.grantee_type = :grantee_type_2" in sql
    assert "conversation_grants.grantee_id = :grantee_id_2" in sql


async def test_mark_conversation_read_requires_exact_runtime_partition():
    captured: dict[str, object] = {}
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(captured, access_conversation_id=None)

    result = await ConversationGrantStore(db).mark_conversation_read(
        "conv_sibling",
        "auth0|viewer",
        scope_partition_key="fake:product:demo/fake:account:athens",
    )

    assert result is None
    sql = str(captured["access_stmt"])
    assert "conversations.scope_partition_key IS NOT DISTINCT FROM :scope_partition_key_1" in sql
    assert "state_upsert_stmt" not in captured


async def test_verify_conversation_access_ignores_soft_delete_filter():
    captured: dict[str, object] = {}
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(captured, access_conversation_id="conv_exists")

    result = await ConversationGrantStore(db).verify_conversation_access(
        "conv_exists",
        "auth0|owner",
        required_access_level="owner",
    )

    assert result is True
    sql = str(captured["access_stmt"])
    assert "conversation_grants" in sql
    assert "conversations.archived_at" not in sql


async def test_conversation_exists_ignores_soft_delete_filter():
    captured: dict[str, object] = {}
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(captured, access_conversation_id="conv_exists")

    result = await ConversationGrantStore(db).conversation_exists("conv_exists")

    assert result is True
    sql = str(captured["access_stmt"])
    assert "conversation_grants" not in sql
    assert "conversations.archived_at" not in sql


async def test_verify_conversation_access_requires_exact_runtime_partition_when_provided():
    captured: dict[str, object] = {}
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(captured, access_conversation_id="conv_exists")

    assert await ConversationGrantStore(db).verify_conversation_access(
        "conv_exists",
        "auth0|owner",
        scope_partition_key="fake:product:demo-product/fake:account:demo-account",
    )

    sql = str(captured["access_stmt"])
    assert "conversations.scope_partition_key = :scope_partition_key_1" in sql


async def test_verify_artifact_mutation_access_uses_one_bounded_authorization_query():
    captured: dict[str, object] = {}
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(captured, access_conversation_id="conv_workflow")

    result = await ConversationGrantStore(db).verify_artifact_mutation_access(
        "conv_workflow",
        "art_review",
        "auth0|reviewer",
    )

    assert result is True
    assert len(captured["execute_calls"]) == 1
    sql = str(captured["access_stmt"].compile(compile_kwargs={"literal_binds": True}))
    assert "conversations.id = 'conv_workflow'" in sql
    assert "conversations.origin_type = 'workflow_chat'" in sql
    assert "conversation_grants.access_level IN ('editor', 'owner')" in sql
    assert "conversation_grants.access_level IN ('viewer', 'editor', 'owner')" in sql
    assert "conversation_markers.kind = 'needs_review'" in sql
    assert "conversation_markers.state = 'active'" in sql
    assert "conversation_markers.source_type = 'artifact'" in sql
    assert "conversation_markers.source_id = 'art_review'" in sql
    assert "conversation_markers.user_id IS NULL" in sql
    assert "conversation_markers.user_id = 'auth0|reviewer'" in sql
