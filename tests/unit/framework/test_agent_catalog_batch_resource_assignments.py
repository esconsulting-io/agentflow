"""Tests for set-based agent resource assignment reads."""

from __future__ import annotations

from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from tests.utils.postgresql_helpers import make_postgresql_db


class _FakeExecuteResult:
    def __init__(self, rows: list[tuple[str, str]]) -> None:
        self._rows = rows

    def fetchall(self) -> list[tuple[str, str]]:
        return list(self._rows)


class _FakeSession:
    def __init__(self, captured: dict[str, object], rows: list[tuple[str, str]]) -> None:
        self._captured = captured
        self._rows = rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, statement, params=None):
        self._captured["execute_count"] = int(self._captured.get("execute_count", 0)) + 1
        self._captured["statement"] = statement
        self._captured["params"] = params
        return _FakeExecuteResult(self._rows)


class _FakeSessionFactory:
    def __init__(self, captured: dict[str, object], rows: list[tuple[str, str]]) -> None:
        self._captured = captured
        self._rows = rows

    def __call__(self):
        return _FakeSession(self._captured, self._rows)


async def test_batch_resource_ids_group_rows_and_key_unassigned_agents() -> None:
    captured: dict[str, object] = {}
    db = make_postgresql_db()
    db._async_session_factory = _FakeSessionFactory(
        captured,
        rows=[
            ("agent-a", "00000000-0000-0000-0000-000000000001"),
            ("agent-a", "00000000-0000-0000-0000-000000000002"),
            ("agent-b", "00000000-0000-0000-0000-000000000003"),
        ],
    )

    result = await AgentAssignmentStore(db).get_skills_by_agent_ids(["agent-a", "agent-b", "agent-unassigned"])

    assert result == {
        "agent-a": [
            "00000000-0000-0000-0000-000000000001",
            "00000000-0000-0000-0000-000000000002",
        ],
        "agent-b": ["00000000-0000-0000-0000-000000000003"],
        "agent-unassigned": [],
    }
    assert captured["execute_count"] == 1
    assert captured["params"] == {"agent_ids": ["agent-a", "agent-b", "agent-unassigned"]}
    sql = str(captured["statement"])
    assert "FROM agent_skills" in sql
    assert "agent_id = ANY(CAST(:agent_ids AS text[]))" in sql
    assert "archived_at IS NULL" in sql
    assert "ORDER BY agent_id, skill_id" in sql


async def test_batch_resource_ids_short_circuit_empty_agent_list() -> None:
    db = make_postgresql_db()

    class _SessionFactoryShouldNotBeCalled:
        def __call__(self):  # pragma: no cover - the test fails if this fires
            raise AssertionError("session factory must not be invoked for empty input")

    db._async_session_factory = _SessionFactoryShouldNotBeCalled()

    assert await AgentAssignmentStore(db).get_artifacts_by_agent_ids([]) == {}


async def test_batch_resource_public_wrappers_target_their_junctions() -> None:
    cases = [
        ("get_knowledge_bases_by_agent_ids", "agent_knowledge_bases", "knowledge_base_id"),
        ("get_skills_by_agent_ids", "agent_skills", "skill_id"),
        ("get_artifacts_by_agent_ids", "agent_artifacts", "artifact_id"),
    ]

    for method_name, expected_table, expected_column in cases:
        captured: dict[str, object] = {}
        db = make_postgresql_db()
        db._async_session_factory = _FakeSessionFactory(captured, rows=[])

        await getattr(AgentAssignmentStore(db), method_name)(["agent-a"])

        sql = str(captured["statement"])
        assert f"FROM {expected_table}" in sql
        assert f"SELECT agent_id, {expected_column}::text" in sql
