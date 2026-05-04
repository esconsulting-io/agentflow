"""Tests for ``GET /artifact-types`` — the catalog list payload.

Mirrors ``test_skills_list_endpoint.py``: the SPA's Artifact Types
settings surface needs an "Agents" column populated from the
``agent_artifacts`` junction joined to ``agents``. Names must arrive
sorted, with an empty list for unbound types.
"""

from __future__ import annotations

import pytest

from app.endpoints import artifact_types as artifact_types_endpoint
from framework.artifacts import Artifact

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _spec(*, id: str, name: str) -> Artifact:
    return Artifact(
        id=id,
        name=name,
        description=f"{name} description",
        body="",
        label=name.title(),
        icon="sparkles",
        default_status="Draft",
        streaming_status="",
    )


@pytest.mark.asyncio
async def test_list_endpoint_populates_agents_per_artifact_type(monkeypatch: pytest.MonkeyPatch) -> None:
    bound = _spec(id="11111111-2222-3333-4444-555555555555", name="tasks_table")
    unbound = _spec(id="22222222-3333-4444-5555-666666666666", name="email_draft")
    multi = _spec(id="33333333-4444-5555-6666-777777777777", name="meeting_recap")

    async def _list_artifacts(*, db) -> list[Artifact]:
        return [bound, unbound, multi]

    async def _agents_by_artifact_type(_db, ids: list[str]) -> dict[str, list[str]]:
        return {
            bound.id: ["AccountAgent"],
            unbound.id: [],
            multi.id: ["MainAgent", "ResearchAgent"],
        }

    async def _get_database():
        return object()

    monkeypatch.setattr(artifact_types_endpoint, "list_artifacts", _list_artifacts)
    monkeypatch.setattr(artifact_types_endpoint, "_agents_by_artifact_type", _agents_by_artifact_type)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)

    response = await artifact_types_endpoint.get_artifact_types()

    assert [r["name"] for r in response] == ["tasks_table", "email_draft", "meeting_recap"]
    assert response[0]["agents"] == ["AccountAgent"]
    assert response[1]["agents"] == []
    assert response[2]["agents"] == ["MainAgent", "ResearchAgent"]


@pytest.mark.asyncio
async def test_list_endpoint_returns_empty_list_when_no_artifact_types(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _list_artifacts(*, db) -> list[Artifact]:
        return []

    async def _agents_by_artifact_type(_db, ids: list[str]) -> dict[str, list[str]]:
        assert ids == [], "helper should not be invoked with stale ids"
        return {}

    async def _get_database():
        return object()

    monkeypatch.setattr(artifact_types_endpoint, "list_artifacts", _list_artifacts)
    monkeypatch.setattr(artifact_types_endpoint, "_agents_by_artifact_type", _agents_by_artifact_type)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)

    response = await artifact_types_endpoint.get_artifact_types()

    assert response == []


@pytest.mark.asyncio
async def test_detail_endpoint_includes_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", name="tasks_table")

    async def _get_artifact(_db, _id_or_name: str) -> Artifact:
        return spec

    async def _agents_by_artifact_type(_db, ids: list[str]) -> dict[str, list[str]]:
        assert ids == [spec.id]
        return {spec.id: ["AccountAgent", "ResearchAgent"]}

    async def _get_database():
        return object()

    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setattr(artifact_types_endpoint, "_agents_by_artifact_type", _agents_by_artifact_type)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)

    response = await artifact_types_endpoint.get_artifact_type_details(id_or_name="tasks_table")

    assert response["agents"] == ["AccountAgent", "ResearchAgent"]
    assert response["body"] == ""
    assert response["name"] == "tasks_table"


@pytest.mark.asyncio
async def test_agents_by_artifact_type_short_circuits_on_empty_input() -> None:
    """No DB session work when there are no artifact-type ids to look up."""

    class _ShouldNotOpen:
        def async_session_factory(self) -> None:  # pragma: no cover - guard
            raise AssertionError("session factory must not be called")

    result = await artifact_types_endpoint._agents_by_artifact_type(_ShouldNotOpen(), [])
    assert result == {}
