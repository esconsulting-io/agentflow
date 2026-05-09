"""Tests for per-agent skill catalog payloads."""

from __future__ import annotations

import pytest

from app.endpoints import skills as skills_endpoint
from framework.skills import Skill

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _skill(*, id: str, name: str) -> Skill:
    return Skill(id=id, name=name, description=f"{name} description", body="")


@pytest.mark.asyncio
async def test_agent_skills_include_registered_support_files(monkeypatch: pytest.MonkeyPatch) -> None:
    brand = _skill(id="11111111-2222-3333-4444-555555555555", name="brand")
    magazine = _skill(id="22222222-3333-4444-5555-666666666666", name="account-magazine")

    class _FakeAgent:
        async def list_skills(self) -> list[Skill]:
            return [brand, magazine]

    class _FakeDB:
        async def get_agent_names_by_skill(self, skill_ids: list[str]) -> dict[str, list[str]]:
            return {sid: ["SnowflakeAgent"] for sid in skill_ids}

    async def _get_agent_by_id(_id: str) -> _FakeAgent:
        return _FakeAgent()

    async def _get_database() -> _FakeDB:
        return _FakeDB()

    async def _list_file_entries(self: Skill, _db: _FakeDB) -> list[dict]:
        if self.name == "brand":
            return [{"path": "references/visual-identity.md", "size": 128}]
        return [
            {"path": "charts/donut.svg", "size": 412},
            {"path": "magazine-base.css", "size": 1024},
        ]

    monkeypatch.setattr(skills_endpoint, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(Skill, "list_file_entries", _list_file_entries)

    response = await skills_endpoint.get_agent_skills(id="agent-1")

    assert response == [
        {
            "id": brand.id,
            "name": "brand",
            "description": "brand description",
            "tags": [],
            "agents": ["SnowflakeAgent"],
            "files": [{"path": "references/visual-identity.md", "size": 128}],
        },
        {
            "id": magazine.id,
            "name": "account-magazine",
            "description": "account-magazine description",
            "tags": [],
            "agents": ["SnowflakeAgent"],
            "files": [
                {"path": "charts/donut.svg", "size": 412},
                {"path": "magazine-base.css", "size": 1024},
            ],
        },
    ]
