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


def _spec(*, id: str, name: str, actions: dict[str, str | None] | None = None) -> Artifact:
    return Artifact(
        id=id,
        name=name,
        description=f"{name} description",
        body="",
        label=name.title(),
        icon="sparkles",
        default_status="Draft",
        in_progress_status="",
        actions=dict(actions or {}),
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
async def test_list_endpoint_includes_code_registered_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    event_only = _spec(id="44444444-5555-6666-7777-888888888888", name="tasks_table")
    backend_routed = _spec(
        id="55555555-6666-7777-8888-999999999999",
        name="draft_agent_automation",
        actions={"automation_created": None, "deleted": None},
    )

    async def _list_artifacts(*, db) -> list[Artifact]:
        return [event_only, backend_routed]

    monkeypatch.setattr(artifact_types_endpoint, "list_artifacts", _list_artifacts)
    _patch_db(monkeypatch, {})

    response = await artifact_types_endpoint.get_artifact_types()
    by_name = {item["name"]: item for item in response}

    assert by_name["tasks_table"]["actions"] == {}
    assert by_name["tasks_table"]["action_names"] == ["task_created", "task_deleted", "task_updated"]
    assert by_name["tasks_table"]["event_actions"] == ["task_created", "task_deleted", "task_updated"]
    assert by_name["tasks_table"]["action_metadata"]["task_created"] == {
        "route": "event",
        "triggers_follow_up": False,
    }

    assert by_name["draft_agent_automation"]["actions"] == {"automation_created": None, "deleted": None}
    assert set(by_name["draft_agent_automation"]["state_actions"]) == {"automation_created", "deleted"}
    assert by_name["draft_agent_automation"]["backend_actions"] == ["create", "pause", "resume", "delete"]
    assert set(by_name["draft_agent_automation"]["action_names"]) == {
        "automation_created",
        "deleted",
        "create",
        "pause",
        "resume",
        "delete",
    }
    assert by_name["draft_agent_automation"]["action_metadata"]["create"] == {
        "route": "backend",
        "triggers_follow_up": False,
        "method": "POST",
        "path": "/artifacts/{artifact_id}/agent-automation",
    }
    assert by_name["draft_agent_automation"]["action_metadata"]["pause"]["payload"] == {"active": False}
    assert by_name["draft_agent_automation"]["action_metadata"]["resume"]["payload"] == {"active": True}


@pytest.mark.asyncio
async def test_list_endpoint_does_not_advertise_missing_db_state_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    backend_routed = _spec(
        id="55555555-6666-7777-8888-999999999999",
        name="draft_agent_automation",
        actions={"automation_created": None},
    )

    async def _list_artifacts(*, db) -> list[Artifact]:
        return [backend_routed]

    monkeypatch.setattr(artifact_types_endpoint, "list_artifacts", _list_artifacts)
    _patch_db(monkeypatch, {})

    response = await artifact_types_endpoint.get_artifact_types()

    assert response[0]["actions"] == {"automation_created": None}
    assert response[0]["state_actions"] == {"automation_created": None}
    assert "deleted" not in response[0]["action_names"]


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
    assert response["actions"] == {}
    assert response["action_names"] == ["task_created", "task_deleted", "task_updated"]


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
