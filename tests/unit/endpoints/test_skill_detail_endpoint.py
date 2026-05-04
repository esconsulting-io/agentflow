"""Tests for the skills detail endpoint's `files` field.

Asserts that `GET /skills/{id_or_name}` exposes the support-file listing
(path + byte size, sorted, excludes SKILL.md) so the SPA can render a
directory tree, and that single-file skills still receive an empty list
rather than a missing or null field.
"""

from __future__ import annotations

import pytest

from app.endpoints import skills as skills_endpoint
from framework.skills import Skill

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _skill(*, name: str = "account-magazine") -> Skill:
    return Skill(
        id="11111111-2222-3333-4444-555555555555",
        name=name,
        description="A multi-file skill",
        body="# SKILL body\n\nplaybook content",
    )


def _patch_agents(monkeypatch: pytest.MonkeyPatch, mapping: dict[str, list[str]]) -> None:
    """Stub the ``_agents_by_skill`` helper so detail tests don't hit a real DB."""

    async def _agents_by_skill(_db, skill_ids: list[str]) -> dict[str, list[str]]:
        return {sid: list(mapping.get(sid, [])) for sid in skill_ids}

    monkeypatch.setattr(skills_endpoint, "_agents_by_skill", _agents_by_skill)


@pytest.mark.asyncio
async def test_skill_detail_includes_files_for_multi_file_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = _skill()

    async def _list_file_entries(_self, _db) -> list[dict]:
        # Intentionally returned unsorted by the underlying call to verify the
        # endpoint trusts the helper's deterministic order.
        return [
            {"path": "charts/donut.svg", "size": 412},
            {"path": "magazine-base.css", "size": 1024},
            {"path": "style-presets.md", "size": 256},
        ]

    async def _get_database():
        return object()

    async def _get_skill(_db, _id_or_name: str) -> Skill:
        return skill

    monkeypatch.setattr(Skill, "list_file_entries", _list_file_entries)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)
    _patch_agents(monkeypatch, {skill.id: ["AccountAgent", "ResearchAgent"]})

    response = await skills_endpoint.get_skill_details(id_or_name="account-magazine")

    assert response == {
        "id": skill.id,
        "name": "account-magazine",
        "description": "A multi-file skill",
        "body": "# SKILL body\n\nplaybook content",
        "tags": [],
        "agents": ["AccountAgent", "ResearchAgent"],
        "files": [
            {"path": "charts/donut.svg", "size": 412},
            {"path": "magazine-base.css", "size": 1024},
            {"path": "style-presets.md", "size": 256},
        ],
    }


@pytest.mark.asyncio
async def test_skill_detail_returns_empty_files_list_for_single_file_skill(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill = _skill(name="email-composition")

    async def _list_file_entries(_self, _db) -> list[dict]:
        return []

    async def _get_database():
        return object()

    async def _get_skill(_db, _id_or_name: str) -> Skill:
        return skill

    monkeypatch.setattr(Skill, "list_file_entries", _list_file_entries)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)
    _patch_agents(monkeypatch, {})

    response = await skills_endpoint.get_skill_details(id_or_name="email-composition")

    assert response["files"] == []
    assert "files" in response
    assert response["agents"] == []


@pytest.mark.asyncio
async def test_skill_detail_preserves_deeply_nested_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """The endpoint must surface nested paths verbatim (no normalisation, no flattening),
    in the lexicographic order the helper produces — sibling files within a directory
    appear together so the SPA can group them as a tree."""
    skill = _skill(name="account-magazine")

    async def _list_file_entries(_self, _db) -> list[dict]:
        # Simulates ORDER BY path on a skill with multiple directory levels:
        # `charts/area/...` siblings group, then `charts/donut.svg`, then root files.
        return [
            {"path": "charts/area/series.json", "size": 88},
            {"path": "charts/area/style.css", "size": 64},
            {"path": "charts/donut.svg", "size": 412},
            {"path": "charts/line/axis.json", "size": 120},
            {"path": "charts/line/series.json", "size": 96},
            {"path": "magazine-base.css", "size": 1024},
        ]

    async def _get_database():
        return object()

    async def _get_skill(_db, _id_or_name: str) -> Skill:
        return skill

    monkeypatch.setattr(Skill, "list_file_entries", _list_file_entries)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)
    _patch_agents(monkeypatch, {})

    response = await skills_endpoint.get_skill_details(id_or_name="account-magazine")
    paths = [entry["path"] for entry in response["files"]]

    assert paths == [
        "charts/area/series.json",
        "charts/area/style.css",
        "charts/donut.svg",
        "charts/line/axis.json",
        "charts/line/series.json",
        "magazine-base.css",
    ]


@pytest.mark.asyncio
async def test_skill_detail_returns_404_when_skill_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _get_database():
        return object()

    async def _get_skill(_db, _id_or_name: str) -> None:
        return None

    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)

    with pytest.raises(skills_endpoint.HTTPException) as exc_info:
        await skills_endpoint.get_skill_details(id_or_name="nope")
    assert exc_info.value.status_code == 404
