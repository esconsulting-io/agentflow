from __future__ import annotations

from types import SimpleNamespace

import pytest

from framework.skills import count_skills_by_agent_ids

pytestmark = pytest.mark.unit


class _Rows:
    def __init__(self, rows: list[tuple[str, int]]) -> None:
        self._rows = rows

    def all(self) -> list[tuple[str, int]]:
        return self._rows


class _Session:
    def __init__(
        self,
        captured: dict[str, object],
        rows: list[tuple[str, int]],
    ) -> None:
        self._captured = captured
        self._rows = rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False

    async def execute(self, statement, params):
        self._captured["query_count"] = int(self._captured.get("query_count", 0)) + 1
        self._captured["statement"] = statement
        self._captured["params"] = params
        return _Rows(self._rows)


@pytest.mark.asyncio
@pytest.mark.parametrize("agent_count", [1, 7])
async def test_count_skills_by_agent_ids_uses_one_active_assignment_query(
    agent_count: int,
) -> None:
    agent_ids = [f"agent-{index}" for index in range(1, agent_count + 1)]
    captured: dict[str, object] = {}
    db = SimpleNamespace(
        async_session_factory=lambda: _Session(
            captured,
            [(agent_ids[0], 3)],
        )
    )

    result = await count_skills_by_agent_ids(db, agent_ids)

    assert captured["query_count"] == 1
    assert result == {agent_id: 3 if agent_id == agent_ids[0] else 0 for agent_id in agent_ids}
    sql = str(captured["statement"])
    assert "FROM agent_skills a JOIN skills s ON s.id = a.skill_id" in sql
    assert "a.is_active = true" in sql
    assert "s.is_active = true" in sql
    assert "s.enabled = true" in sql
    assert "GROUP BY a.agent_id" in sql
    assert captured["params"] == {"agent_ids": agent_ids}


@pytest.mark.asyncio
async def test_count_skills_by_agent_ids_skips_empty_queries() -> None:
    class _SessionFactoryShouldNotBeCalled:
        def __call__(self):
            raise AssertionError("empty input must not open a database session")

    db = SimpleNamespace(async_session_factory=_SessionFactoryShouldNotBeCalled())

    assert await count_skills_by_agent_ids(db, []) == {}
