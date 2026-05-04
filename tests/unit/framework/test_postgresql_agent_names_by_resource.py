"""Unit tests for the agent-name-by-resource junction helper.

Pins the SQL emitted by ``PostgreSQLDatabase._get_agent_names_by_resource``
and the public ``get_agent_names_by_{kb,skill,artifact}`` wrappers. The SPA's
KB / Skills / Artifact-Types settings tables all read this output to render
the per-resource Agents chip column; the contract is "every input id is
keyed in the result, sorted agent names within each".
"""

from __future__ import annotations

import pytest

from framework.database.base import DatabaseConfig
from framework.database.postgresql import PostgreSQLDatabase


class _FakeExecuteResult:
    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[str, str]]:
        return list(self._rows)


class _FakeSession:
    def __init__(self, captured: dict[str, object], rows: list[tuple[str, str]]) -> None:
        self._captured = captured
        self._rows = rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, stmt, params=None):
        self._captured["stmt"] = stmt
        self._captured["params"] = params
        return _FakeExecuteResult(self._rows)


class _FakeSessionFactory:
    def __init__(self, captured: dict[str, object], rows: list[tuple[str, str]]) -> None:
        self._captured = captured
        self._rows = rows

    def __call__(self):
        return _FakeSession(self._captured, self._rows)


def _make_db() -> PostgreSQLDatabase:
    return PostgreSQLDatabase(
        DatabaseConfig(database_type="postgresql", connection_string="postgresql+asyncpg://example/db")
    )


@pytest.mark.asyncio
async def test_short_circuits_on_empty_input() -> None:
    """No DB session is opened when there are no ids to look up — guards against
    binding an empty array to ``ANY(:ids)`` (which would silently match nothing
    but still pay the round-trip)."""
    db = _make_db()

    class _SessionFactoryShouldNotBeCalled:
        def __call__(self):  # pragma: no cover - the test fails if this fires
            raise AssertionError("session factory must not be invoked for empty input")

    db._async_session_factory = _SessionFactoryShouldNotBeCalled()

    result = await db._get_agent_names_by_resource("agent_skills", "skill_id", [])
    assert result == {}


@pytest.mark.asyncio
async def test_keys_every_input_id_even_when_unbound() -> None:
    """The mapping pre-builds an empty list for every input id so callers can
    index with ``mapping[id]`` instead of ``.get(id, [])``. Verifies the
    promise holds when the DB returns rows for only a subset."""
    captured: dict[str, object] = {}
    db = _make_db()
    db._async_session_factory = _FakeSessionFactory(
        captured,
        rows=[("11111111-2222-3333-4444-555555555555", "AccountAgent")],
    )

    result = await db._get_agent_names_by_resource(
        "agent_skills",
        "skill_id",
        [
            "11111111-2222-3333-4444-555555555555",
            "22222222-3333-4444-5555-666666666666",
        ],
    )

    assert result == {
        "11111111-2222-3333-4444-555555555555": ["AccountAgent"],
        "22222222-3333-4444-5555-666666666666": [],
    }


@pytest.mark.asyncio
async def test_emits_join_against_active_agents_with_uuid_array_binding() -> None:
    """Pin the SQL shape — joins junction → agents on agent_id = id, filters both
    sides on is_active, ANY-matches the resource id column, and orders for stable
    output. Refactors that drop any of these guarantees would corrupt the
    Agents chip column the SPA renders from this payload."""
    captured: dict[str, object] = {}
    db = _make_db()
    db._async_session_factory = _FakeSessionFactory(captured, rows=[])

    await db._get_agent_names_by_resource(
        "agent_skills",
        "skill_id",
        ["11111111-2222-3333-4444-555555555555"],
    )

    sql = str(captured["stmt"])
    assert "FROM agent_skills j JOIN agents a ON a.id = j.agent_id" in sql
    assert "j.is_active = true" in sql
    assert "a.is_active = true" in sql
    assert "j.skill_id = ANY(:ids)" in sql
    assert "ORDER BY j.skill_id, a.name" in sql

    params = captured["params"]
    assert isinstance(params, dict)
    # Param is a list of UUID objects (asyncpg encodes those into a uuid[] array
    # for the ANY(...) match) — not strings, which would round-trip as text.
    import uuid as _uuid

    assert all(isinstance(value, _uuid.UUID) for value in params["ids"])


@pytest.mark.asyncio
async def test_public_wrappers_target_the_right_junctions() -> None:
    """The 3 public helpers must point at the correct ``(table, fk_column)``
    pair so an artifact-type lookup never accidentally selects from
    ``agent_skills`` or vice versa."""
    cases = [
        ("get_agent_names_by_kb", "agent_knowledge_bases", "knowledge_base_id"),
        ("get_agent_names_by_skill", "agent_skills", "skill_id"),
        ("get_agent_names_by_artifact", "agent_artifacts", "artifact_id"),
    ]
    for method_name, expected_table, expected_col in cases:
        captured: dict[str, object] = {}
        db = _make_db()
        db._async_session_factory = _FakeSessionFactory(captured, rows=[])

        await getattr(db, method_name)(["11111111-2222-3333-4444-555555555555"])

        sql = str(captured["stmt"])
        assert f"FROM {expected_table} j" in sql, f"{method_name} should query {expected_table}"
        assert f"j.{expected_col} = ANY(:ids)" in sql, f"{method_name} should filter on {expected_col}"
