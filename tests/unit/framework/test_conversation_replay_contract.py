from __future__ import annotations

import pytest

import framework.services.conversation_service as conversation_service_module
from framework.database.base import DatabaseConfig
from framework.database.postgresql import PostgreSQLDatabase


class _FakeScalarResult:
    def all(self):
        return []


class _FakeExecuteResult:
    def scalars(self):
        return _FakeScalarResult()


class _FakeSession:
    def __init__(self, captured: dict[str, object]) -> None:
        self._captured = captured

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt):
        self._captured["stmt"] = stmt
        return _FakeExecuteResult()


class _FakeSessionFactory:
    def __init__(self, captured: dict[str, object]) -> None:
        self._captured = captured

    def __call__(self):
        return _FakeSession(self._captured)


@pytest.mark.asyncio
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
        ):
            captured["conversation_id"] = conversation_id
            captured["parent_call_id"] = parent_call_id
            captured["limit"] = limit
            captured["offset"] = offset
            return []

    async def _fake_get_database():
        return _FakeDb()

    monkeypatch.setattr(conversation_service_module, "get_database", _fake_get_database)

    result = await conversation_service_module.ConversationService.get_conversation_parts("conv_test")

    assert result == []
    assert captured == {
        "conversation_id": "conv_test",
        "parent_call_id": "__unset__",
        "limit": None,
        "offset": 0,
    }


@pytest.mark.asyncio
async def test_postgresql_reader_omits_limit_clause_when_unbounded():
    captured: dict[str, object] = {}
    db = PostgreSQLDatabase(
        DatabaseConfig(
            database_type="postgresql",
            connection_string="postgresql+asyncpg://example/db",
        )
    )
    db._async_session_factory = _FakeSessionFactory(captured)

    parts = await db.get_conversation_parts("conv_test", limit=None)

    assert parts == []
    stmt = captured["stmt"]
    assert getattr(stmt, "_limit_clause", None) is None


@pytest.mark.asyncio
async def test_postgresql_reader_min_seq_uses_strict_greater_than():
    """Regression for the Bugbot finding on #216: ``min_seq`` must filter
    with strict ``>``, not ``>=``. Callers pass ``min_seq=cached_max_seq``
    expecting parts *newer* than the boundary; using ``>=`` silently
    returns the boundary part too, which:
    - Makes the history rebuilder's incremental cache check never see an
      empty result and always fall through to a full rebuild.
    - Duplicates the last summarized part in the memory-checkpoint window.

    We assert on the generated SQL expression so the contract is enforced
    at the lowest level.
    """
    captured: dict[str, object] = {}
    db = PostgreSQLDatabase(
        DatabaseConfig(
            database_type="postgresql",
            connection_string="postgresql+asyncpg://example/db",
        )
    )
    db._async_session_factory = _FakeSessionFactory(captured)

    await db.get_conversation_parts("conv_test", min_seq=42)

    # The SQL statement should contain ``seq > 42`` (strict greater), not
    # ``seq >= 42``. Compile the where clause and inspect the operator.
    stmt = captured["stmt"]
    compiled = str(stmt.compile(compile_kwargs={"literal_binds": True}))
    # Accept either "seq > 42" or "conversation_parts.seq > 42" etc.
    assert "seq > 42" in compiled, f"Expected strict '>' filter, got: {compiled}"
    assert "seq >= 42" not in compiled, f"Must NOT use '>=' filter, got: {compiled}"
