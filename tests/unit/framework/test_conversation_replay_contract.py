from __future__ import annotations

import pytest

import agentflow_core.conversation_management.conversation_service as conversation_service_module
from agentflow_core.conversations import history_reads
from agentflow_core.database.conversation_grant_store import ConversationGrantStore
from agentflow_core.database.conversation_part_read_store import ConversationPartReadStore
from tests.utils.postgresql_helpers import make_postgresql_db


class _FakeScalarResult:
    def all(self):
        return []


class _FakeExecuteResult:
    def __init__(self, *, scalar_one_or_none=None):
        self._scalar_one_or_none = scalar_one_or_none

    def scalars(self):
        return _FakeScalarResult()

    def scalar_one_or_none(self):
        return self._scalar_one_or_none


class _FakeSession:
    def __init__(self, captured: dict[str, object]) -> None:
        self._captured = captured

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt):
        self._captured["stmt"] = stmt
        return self._captured.get("execute_result", _FakeExecuteResult())


class _FakeSessionFactory:
    def __init__(self, captured: dict[str, object]) -> None:
        self._captured = captured

    def __call__(self):
        return _FakeSession(self._captured)


async def test_conversation_service_parts_default_to_unbounded_history(monkeypatch):
    captured: dict[str, object] = {}

    class _FakeDb:
        async def get_conversation_parts(
            self,
            conversation_id: str,
            *,
            parent_call_id: str | None = "__unset__",
            limit: int | None = None,
            offset: int = 0,
            min_seq: int | None = None,  # noqa: ARG002
            max_seq: int | None = None,
            part_type: str | None = None,
            part_types=None,
            root_call_id: str | None = None,
            extra_metadata_contains: dict[str, object] | None = None,
            include_replaced: bool = False,
            omit_summarized_tool_output: bool = False,  # noqa: ARG002
            hydrate_trace_payloads: bool = True,
            newest_first: bool = False,
            root_scope_only: bool = False,
            session: object | None = None,
        ):
            captured["conversation_id"] = conversation_id
            captured["session"] = session
            captured["parent_call_id"] = parent_call_id
            captured["limit"] = limit
            captured["offset"] = offset
            captured["part_type"] = part_type
            captured["part_types"] = part_types
            captured["max_seq"] = max_seq
            captured["root_call_id"] = root_call_id
            captured["extra_metadata_contains"] = extra_metadata_contains
            captured["include_replaced"] = include_replaced
            captured["hydrate_trace_payloads"] = hydrate_trace_payloads
            captured["newest_first"] = newest_first
            captured["root_scope_only"] = root_scope_only
            return []

    async def _fake_get_database():
        return _FakeDb()

    monkeypatch.setattr(history_reads, "ConversationPartReadStore", lambda owner: owner)
    monkeypatch.setattr(history_reads, "get_database", _fake_get_database)

    result = await conversation_service_module.ConversationService.get_conversation_parts("conv_test")

    assert result == []
    assert captured == {
        "conversation_id": "conv_test",
        "session": None,
        "parent_call_id": "__unset__",
        "limit": None,
        "offset": 0,
        "max_seq": None,
        "part_type": None,
        "part_types": None,
        "root_call_id": None,
        "extra_metadata_contains": None,
        "include_replaced": False,
        "hydrate_trace_payloads": True,
        "newest_first": False,
        "root_scope_only": False,
    }


async def test_postgresql_reader_omits_limit_clause_when_unbounded():
    captured: dict[str, object] = {}
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(captured)

    parts = await ConversationPartReadStore(db).get_conversation_parts("conv_test", limit=None)

    assert parts == []
    stmt = captured["stmt"]
    assert getattr(stmt, "_limit_clause", None) is None


async def test_postgresql_reader_min_seq_uses_strict_greater_than():
    """Regression for the Bugbot finding on #216: ``min_seq`` must filter
    with strict ``>``, not ``>=``. Callers pass ``min_seq`` expecting parts
    *newer* than the boundary; using ``>=`` silently returns the boundary
    part too, which duplicates the last summarized part in the
    memory-checkpoint window.

    We assert on the generated SQL expression so the contract is enforced
    at the lowest level.
    """
    captured: dict[str, object] = {}
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(captured)

    await ConversationPartReadStore(db).get_conversation_parts("conv_test", min_seq=42)

    # The SQL statement should contain ``seq > 42`` (strict greater), not
    # ``seq >= 42``. Compile the where clause and inspect the operator.
    stmt = captured["stmt"]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    # Accept either "seq > 42" or "conversation_parts.seq > 42" etc.
    assert "seq > 42" in compiled, f"Expected strict '>' filter, got: {compiled}"
    assert "seq >= 42" not in compiled, f"Must NOT use '>=' filter, got: {compiled}"


async def test_verify_conversation_access_scopes_to_viewer_grants_when_user_id_provided():
    captured: dict[str, object] = {}
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(captured)

    allowed = await ConversationGrantStore(db).verify_conversation_access("conv_test", user_id="auth0|viewer")

    assert allowed is False
    stmt = captured["stmt"]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    where_clause = compiled.split("WHERE", 1)[1]
    assert "conversations.id = 'conv_test'" in where_clause
    assert "conversation_grants" in where_clause
    assert "conversation_grants.grantee_id = 'auth0|viewer'" in where_clause
    assert "conversation_grants.grantee_id = '*'" in where_clause
    assert "conversation_grants.access_level IN ('viewer', 'editor', 'owner')" in where_clause
    assert " OR " in where_clause


async def test_conversation_exists_checks_only_the_tenant_local_row():
    captured: dict[str, object] = {}
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(captured)

    exists = await ConversationGrantStore(db).conversation_exists("conv_test")

    assert exists is False
    stmt = captured["stmt"]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    where_clause = compiled.split("WHERE", 1)[1]
    assert "conversations.id = 'conv_test'" in where_clause
    assert "conversation_grants" not in where_clause
    assert "grantee_id =" not in where_clause


async def test_verify_conversation_access_rejects_missing_identity():
    captured: dict[str, object] = {}
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(captured)

    with pytest.raises(ValueError, match="grantee_id is required"):
        await ConversationGrantStore(db).verify_conversation_access("conv_test", user_id=None)  # type: ignore[arg-type]

    assert "stmt" not in captured
