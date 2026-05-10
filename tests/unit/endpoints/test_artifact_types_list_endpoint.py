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
        in_progress_status="",
    )


def _patch_db(monkeypatch: pytest.MonkeyPatch, agents: dict[str, list[str]]) -> None:
    """Replace ``get_database()`` with a stub whose ``get_agent_names_by_artifact``
    returns the supplied mapping (empty list for ids not present)."""

    class _FakeDB:
        async def get_agent_names_by_artifact(self, ids: list[str]) -> dict[str, list[str]]:
            return {tid: list(agents.get(tid, [])) for tid in ids}

    fake = _FakeDB()

    async def _get_database():
        return fake

    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)


@pytest.mark.asyncio
async def test_list_endpoint_populates_agents_per_artifact_type(monkeypatch: pytest.MonkeyPatch) -> None:
    bound = _spec(id="11111111-2222-3333-4444-555555555555", name="tasks_table")
    unbound = _spec(id="22222222-3333-4444-5555-666666666666", name="email_draft")
    multi = _spec(id="33333333-4444-5555-6666-777777777777", name="meeting_recap")

    async def _list_artifacts(*, db) -> list[Artifact]:
        return [bound, unbound, multi]

    monkeypatch.setattr(artifact_types_endpoint, "list_artifacts", _list_artifacts)
    _patch_db(
        monkeypatch,
        {
            bound.id: ["AccountAgent"],
            multi.id: ["MainAgent", "ResearchAgent"],
        },
    )

    response = await artifact_types_endpoint.get_artifact_types()

    assert [r["name"] for r in response] == ["tasks_table", "email_draft", "meeting_recap"]
    assert response[0]["agents"] == ["AccountAgent"]
    assert response[1]["agents"] == []
    assert response[2]["agents"] == ["MainAgent", "ResearchAgent"]


@pytest.mark.asyncio
async def test_list_endpoint_returns_empty_list_when_no_artifact_types(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _list_artifacts(*, db) -> list[Artifact]:
        return []

    monkeypatch.setattr(artifact_types_endpoint, "list_artifacts", _list_artifacts)
    _patch_db(monkeypatch, {})

    response = await artifact_types_endpoint.get_artifact_types()

    assert response == []


@pytest.mark.asyncio
async def test_detail_endpoint_includes_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", name="tasks_table")

    async def _get_artifact(_db, _id_or_name: str) -> Artifact:
        return spec

    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    _patch_db(monkeypatch, {spec.id: ["AccountAgent", "ResearchAgent"]})

    response = await artifact_types_endpoint.get_artifact_type_details(id_or_name="tasks_table")

    assert response["agents"] == ["AccountAgent", "ResearchAgent"]
    assert response["body"] == ""
    assert response["name"] == "tasks_table"


@pytest.mark.asyncio
async def test_manifest_endpoint_returns_generated_artifact_manifests(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = [
        {
            "type": "draft_agent_automation",
            "display": "Agent Automation Draft",
            "actions": ["create"],
            "state": {},
            "preview": True,
        }
    ]

    monkeypatch.setattr(artifact_types_endpoint, "artifact_manifests", lambda: expected)

    assert await artifact_types_endpoint.get_artifact_type_manifests() == expected
