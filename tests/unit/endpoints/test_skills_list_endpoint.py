"""Tests for ``GET /skills`` — the catalog list payload.

The list endpoint surfaces ``agents`` alongside ``tags`` so the SPA's
settings/skills page can render the agent-binding chip column. The agent
names come from the ``agent_skills`` junction joined to ``agents`` and
must arrive sorted, with an empty list for unbound skills.
"""

from __future__ import annotations

import pytest

from app.endpoints import skills as skills_endpoint
from framework.skills import Skill

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _skill(*, id: str, name: str) -> Skill:
    return Skill(id=id, name=name, description=f"{name} description", body="")


def _patch_db(monkeypatch: pytest.MonkeyPatch, agents: dict[str, list[str]]) -> None:
    """Replace ``get_database()`` with a stub whose ``get_agent_names_by_skill``
    returns the supplied mapping (empty list for ids not present)."""

    class _FakeDB:
        async def get_agent_names_by_skill(self, skill_ids: list[str]) -> dict[str, list[str]]:
            return {sid: list(agents.get(sid, [])) for sid in skill_ids}

    fake = _FakeDB()

    async def _get_database():
        return fake

    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)


@pytest.mark.asyncio
async def test_list_endpoint_populates_agents_per_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    bound = _skill(id="11111111-2222-3333-4444-555555555555", name="account-magazine")
    unbound = _skill(id="22222222-3333-4444-5555-666666666666", name="email-composition")
    multi = _skill(id="33333333-4444-5555-6666-777777777777", name="meeting-recap")

    async def _list_skills(*, db) -> list[Skill]:
        return [bound, unbound, multi]

    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    _patch_db(
        monkeypatch,
        {
            bound.id: ["AccountAgent"],
            multi.id: ["MainAgent", "ResearchAgent"],
        },
    )

    response = await skills_endpoint.get_skills()

    assert [r["name"] for r in response] == ["account-magazine", "email-composition", "meeting-recap"]
    assert response[0]["agents"] == ["AccountAgent"]
    assert response[1]["agents"] == []
    assert response[2]["agents"] == ["MainAgent", "ResearchAgent"]


@pytest.mark.asyncio
async def test_list_endpoint_can_include_registered_support_files(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = _skill(id="11111111-2222-3333-4444-555555555555", name="account-magazine")

    async def _list_skills(*, db) -> list[Skill]:
        return [skill]

    async def _list_file_entries(self: Skill, db) -> list[dict[str, int | str]]:
        return [{"path": "references/voice.md", "size": 42}] if self.id == skill.id else []

    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    monkeypatch.setattr(Skill, "list_file_entries", _list_file_entries)
    _patch_db(monkeypatch, {skill.id: ["MainAgent"]})

    response = await skills_endpoint.get_skills(include_files=True)

    assert response == [
        {
            "id": skill.id,
            "name": "account-magazine",
            "description": "account-magazine description",
            "tags": [],
            "agents": ["MainAgent"],
            "files": [{"path": "references/voice.md", "size": 42}],
        }
    ]


@pytest.mark.asyncio
async def test_list_endpoint_returns_empty_list_when_no_skills(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _list_skills(*, db) -> list[Skill]:
        return []

    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    _patch_db(monkeypatch, {})

    response = await skills_endpoint.get_skills()

    assert response == []
