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


@pytest.mark.asyncio
async def test_list_endpoint_populates_agents_per_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    bound = _skill(id="11111111-2222-3333-4444-555555555555", name="account-magazine")
    unbound = _skill(id="22222222-3333-4444-5555-666666666666", name="email-composition")
    multi = _skill(id="33333333-4444-5555-6666-777777777777", name="meeting-recap")

    async def _list_skills(*, db) -> list[Skill]:
        return [bound, unbound, multi]

    async def _agents_by_skill(_db, skill_ids: list[str]) -> dict[str, list[str]]:
        # Mirrors what the real helper returns: every input id is keyed,
        # with an empty list for skills that have no active bindings.
        return {
            bound.id: ["AccountAgent"],
            unbound.id: [],
            multi.id: ["MainAgent", "ResearchAgent"],
        }

    async def _get_database():
        return object()

    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    monkeypatch.setattr(skills_endpoint, "_agents_by_skill", _agents_by_skill)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)

    response = await skills_endpoint.get_skills()

    assert [r["name"] for r in response] == ["account-magazine", "email-composition", "meeting-recap"]
    assert response[0]["agents"] == ["AccountAgent"]
    assert response[1]["agents"] == []
    assert response[2]["agents"] == ["MainAgent", "ResearchAgent"]


@pytest.mark.asyncio
async def test_list_endpoint_returns_empty_list_when_no_skills(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _list_skills(*, db) -> list[Skill]:
        return []

    async def _agents_by_skill(_db, skill_ids: list[str]) -> dict[str, list[str]]:
        assert skill_ids == [], "helper should not be invoked with stale ids"
        return {}

    async def _get_database():
        return object()

    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    monkeypatch.setattr(skills_endpoint, "_agents_by_skill", _agents_by_skill)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)

    response = await skills_endpoint.get_skills()

    assert response == []


@pytest.mark.asyncio
async def test_agents_by_skill_short_circuits_on_empty_input() -> None:
    """No DB session work when there are no skill ids to look up."""

    class _ShouldNotOpen:
        def async_session_factory(self) -> None:  # pragma: no cover - guard
            raise AssertionError("session factory must not be called")

    result = await skills_endpoint._agents_by_skill(_ShouldNotOpen(), [])
    assert result == {}
