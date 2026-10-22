from __future__ import annotations

import json

import pytest

from framework.database._agent_catalog_mixin import _AgentCatalogMixin

pytestmark = [pytest.mark.unit, pytest.mark.fast]


class _Result:
    def __init__(self, count: int) -> None:
        self._count = count

    def all(self) -> list[tuple[int]]:
        return [(1,)] * self._count


class _Session:
    def __init__(self) -> None:
        self.execute_calls: list[tuple[str, dict[str, str]]] = []
        self.commit_count = 0

    async def __aenter__(self) -> _Session:
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False

    async def execute(self, statement, params: dict[str, str]) -> _Result:
        self.execute_calls.append((str(statement), params))
        return _Result(len(json.loads(params["bindings"])))

    async def commit(self) -> None:
        self.commit_count += 1


class _SessionFactory:
    def __init__(self, session: _Session) -> None:
        self.session = session
        self.open_count = 0

    def __call__(self) -> _Session:
        self.open_count += 1
        return self.session


@pytest.mark.asyncio
@pytest.mark.parametrize("assignment_count", [1, 500])
async def test_default_resource_seeding_has_constant_session_and_query_count(assignment_count: int) -> None:
    session = _Session()
    factory = _SessionFactory(session)
    catalog = _AgentCatalogMixin()
    catalog.async_session_factory = factory
    skill_assignments = [
        (f"00000000-0000-4000-8000-{index:012d}", "11111111-1111-4111-8111-111111111111")
        for index in range(assignment_count)
    ]
    artifact_assignments = [
        (f"00000000-0000-4000-8000-{index:012d}", "22222222-2222-4222-8222-222222222222")
        for index in range(assignment_count)
    ]

    inserted = await catalog.assign_default_resources_if_absent(
        skill_assignments=skill_assignments,
        artifact_assignments=artifact_assignments,
    )

    assert inserted == (assignment_count, assignment_count)
    assert factory.open_count == 1
    assert len(session.execute_calls) == 2
    assert session.commit_count == 1
    assert "jsonb_to_recordset" in session.execute_calls[0][0]
    assert "ON CONFLICT (agent_id, skill_id) DO NOTHING" in session.execute_calls[0][0]
    assert "ON CONFLICT (agent_id, artifact_id) DO NOTHING" in session.execute_calls[1][0]


@pytest.mark.asyncio
@pytest.mark.parametrize("assignment_count", [1, 500])
async def test_installation_exclusions_have_constant_session_and_query_count(assignment_count: int) -> None:
    session = _Session()
    factory = _SessionFactory(session)
    catalog = _AgentCatalogMixin()
    catalog.async_session_factory = factory
    assignments = [("MainAgent", f"00000000-0000-4000-8000-{index:012d}") for index in range(assignment_count)]

    await catalog.apply_resource_assignment_exclusions(skill_assignments=assignments, artifact_assignments=assignments)

    assert factory.open_count == 1
    assert len(session.execute_calls) == 2
    assert session.commit_count == 1
