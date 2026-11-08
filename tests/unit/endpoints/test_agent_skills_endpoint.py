"""Tests for per-agent skill catalog payloads and attach/enable flows."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from app.endpoints import shared as shared_endpoint, skills as skills_endpoint
from framework.skills import Skill, SkillFileEntry
from tests.fixtures.skills import build_skill


@asynccontextmanager
async def _read_session():
    yield AsyncMock()


pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _current_user() -> SimpleNamespace:
    return SimpleNamespace(user_id="auth0|admin", tenant_name="tenant-a", principal_type="user")


def _patch_admin_lookup(monkeypatch, *, is_admin: bool = False) -> None:
    async def _is_tenant_admin_principal(_current_user, *, detail: str) -> bool:
        return is_admin

    monkeypatch.setattr(skills_endpoint, "is_tenant_admin_principal", _is_tenant_admin_principal)


def _wire(value):
    """Return the JSON object shape a handler result serializes to."""
    if isinstance(value, list):
        return [_wire(item) for item in value]
    return value.model_dump(exclude_unset=True)


def _skill(*, id: str, name: str) -> Skill:
    return build_skill(id=id, name=name, description=f"{name} description", body="", frontmatter={})


def _expected_skill_fields(skill: Skill) -> dict:
    managed = skill.name == "brand"
    return {
        "required_tools": sorted(skill.required_tools),
        "required_skills": [],
        "required_artifacts": sorted(skill.required_artifacts),
        "available": skill.is_available,
        "available_in_catalog": skill.is_available_in_catalog,
        "registered_to_agent": skill.is_registered_to_agent,
        "origin": "system",
        "editable": False,
        "managed": managed,
        "default_for_new_agent": False,
        "revision": skill.revision,
        "owner_scope": skill.owner_scope.model_dump() if skill.owner_scope is not None else None,
        "created_by_user_id": None,
        "created_at": None,
        "updated_at": None,
    }


@pytest.mark.asyncio
async def test_agent_skills_include_registered_support_files(monkeypatch: pytest.MonkeyPatch) -> None:
    brand = _skill(id="11111111-2222-3333-4444-555555555555", name="brand")
    magazine = _skill(id="22222222-3333-4444-5555-666666666666", name="account-magazine")

    class _FakeDB:
        async_session_factory = staticmethod(_read_session)

        async def get_agent_names_by_skill(self, skill_ids: list[str], *, session=None) -> dict[str, list[str]]:
            return {sid: ["SnowflakeAgent"] for sid in skill_ids}

    async def _get_agent_by_id(_id: str, *, session=None):
        return type("_FakeAgent", (), {"_db_agent_id": "agent-1"})()

    async def _get_database() -> _FakeDB:
        return _FakeDB()

    async def _list_skills(
        *, db: _FakeDB, agent_id: str, include_disabled: bool = False, include_unavailable: bool = False, session=None
    ) -> list[Skill]:
        assert agent_id == "agent-1"
        assert include_disabled is False
        return [brand, magazine]

    async def _list_skill_file_entries(
        _db: _FakeDB, skill_ids: list[str], *, session=None
    ) -> dict[str, list[SkillFileEntry]]:
        assert skill_ids == [brand.id, magazine.id]
        return {
            brand.id: [SkillFileEntry(path="references/visual-identity.md", size=128)],
            magazine.id: [
                SkillFileEntry(path="charts/donut.svg", size=412),
                SkillFileEntry(path="magazine-base.css", size=1024),
            ],
        }

    monkeypatch.setattr(skills_endpoint, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(skills_endpoint, "get_active_agent_catalog_entry", _get_agent_by_id)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    monkeypatch.setattr(skills_endpoint, "list_skill_file_entries", _list_skill_file_entries)
    _patch_admin_lookup(monkeypatch, is_admin=False)

    response = _wire(await skills_endpoint.get_agent_skills(agent_id="agent-1", current_user=_current_user()))

    assert response == [
        {
            "id": brand.id,
            "name": "brand",
            "description": "brand description",
            "tags": [],
            **_expected_skill_fields(brand),
            "agents": ["SnowflakeAgent"],
            "files": [{"path": "references/visual-identity.md", "size": 128}],
        },
        {
            "id": magazine.id,
            "name": "account-magazine",
            "description": "account-magazine description",
            "tags": [],
            **_expected_skill_fields(magazine),
            "agents": ["SnowflakeAgent"],
            "files": [
                {"path": "charts/donut.svg", "size": 412},
                {"path": "magazine-base.css", "size": 1024},
            ],
        },
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("skill_count", [1, 7])
async def test_agent_skills_file_query_count_is_constant(
    monkeypatch: pytest.MonkeyPatch,
    skill_count: int,
) -> None:
    skills = [
        _skill(id=f"{index:08d}-2222-4222-8222-222222222222", name=f"skill-{index:02d}")
        for index in range(1, skill_count + 1)
    ]
    query_counts = {"catalog": 0, "agents": 0, "files": 0}

    class _FakeDB:
        async_session_factory = staticmethod(_read_session)

        async def get_agent_names_by_skill(self, skill_ids: list[str], *, session=None) -> dict[str, list[str]]:
            query_counts["agents"] += 1
            return {skill_id: ["MainAgent"] for skill_id in skill_ids}

    async def _get_agent_by_id(_id: str, *, session=None):
        return SimpleNamespace(_db_agent_id="agent-db-id")

    async def _get_database() -> _FakeDB:
        return _FakeDB()

    async def _list_skills(
        *, db: _FakeDB, agent_id: str, include_disabled: bool = False, include_unavailable: bool = False, session=None
    ) -> list[Skill]:
        query_counts["catalog"] += 1
        assert agent_id == "agent-db-id"
        return skills

    async def _list_skill_file_entries(
        db: _FakeDB,
        skill_ids: list[str],
        *,
        session=None,
    ) -> dict[str, list[SkillFileEntry]]:
        query_counts["files"] += 1
        assert skill_ids == [skill.id for skill in skills]
        return {skill_id: [SkillFileEntry(path="references/guide.md", size=8)] for skill_id in skill_ids}

    async def _individual_file_query_must_not_run(self: Skill, db: _FakeDB) -> list[dict]:
        raise AssertionError(f"per-skill file query ran for {self.id}")

    monkeypatch.setattr(skills_endpoint, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(skills_endpoint, "get_active_agent_catalog_entry", _get_agent_by_id)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    monkeypatch.setattr(skills_endpoint, "list_skill_file_entries", _list_skill_file_entries)
    monkeypatch.setattr(Skill, "list_file_entries", _individual_file_query_must_not_run)

    _patch_admin_lookup(monkeypatch, is_admin=False)
    response = _wire(await skills_endpoint.get_agent_skills(agent_id="agent-id", current_user=_current_user()))

    assert len(response) == skill_count
    assert query_counts == {"catalog": 1, "agents": 1, "files": 1}


def _stub_skill_write(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _require_skill_write(_current_user) -> None:
        return None

    monkeypatch.setattr(skills_endpoint, "_require_skill_write", _require_skill_write)


@pytest.mark.asyncio
async def test_attach_skill_validates_before_assigning_and_provisions(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = _skill(id="11111111-2222-3333-4444-555555555555", name="account-magazine")
    db = object()

    async def _get_agent_by_id(_id: str):
        return SimpleNamespace(_db_agent_id="agent-db-id")

    async def _get_database():
        return db

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False, **_kwargs) -> Skill:
        assert include_disabled is True
        return skill

    _stub_skill_write(monkeypatch)
    monkeypatch.setattr(skills_endpoint, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(skills_endpoint, "get_active_agent_catalog_entry", _get_agent_by_id)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)
    transaction = AsyncMock()
    monkeypatch.setattr(shared_endpoint, "attach_agent_resource_with_required_tools_in_transaction", transaction)
    runtime_cache = AsyncMock()
    monkeypatch.setattr(shared_endpoint, "invalidate_agent_resource_runtime_cache", runtime_cache)
    monkeypatch.setattr(skills_endpoint, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)

    response = await skills_endpoint.attach_skill_to_agent(
        agent_id="agent-1",
        skill_id=skill.id,
        current_user=SimpleNamespace(tenant_name="tenant-a"),
    )

    transaction.assert_awaited_once_with(
        db,
        "agent-db-id",
        resource_type="skill",
        resource_id=skill.id,
    )
    runtime_cache.assert_awaited_once_with(
        "agent-db-id",
        tools=True,
        operation="skill attachment",
    )
    assert response.message == f"Skill '{skill.id}' attached to agent 'agent-1'"


@pytest.mark.asyncio
async def test_attach_skill_409_leaves_assignment_unpersisted(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = _skill(id="11111111-2222-3333-4444-555555555555", name="account-magazine")
    db = object()

    async def _get_agent_by_id(_id: str):
        return SimpleNamespace(_db_agent_id="agent-db-id")

    async def _get_database():
        return db

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False, **_kwargs) -> Skill:
        assert include_disabled is True
        return skill

    _stub_skill_write(monkeypatch)
    monkeypatch.setattr(skills_endpoint, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(skills_endpoint, "get_active_agent_catalog_entry", _get_agent_by_id)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)
    monkeypatch.setattr(
        shared_endpoint,
        "attach_agent_resource_with_required_tools_in_transaction",
        AsyncMock(side_effect=ValueError("Required tools are missing or inactive: load_skill")),
    )
    monkeypatch.setattr(
        skills_endpoint,
        "invalidate_tenant_prompt_block_cache",
        lambda _tenant: pytest.fail("nothing changed, prompt cache must stay untouched"),
    )

    with pytest.raises(HTTPException) as exc:
        await skills_endpoint.attach_skill_to_agent(
            agent_id="agent-1",
            skill_id=skill.id,
            current_user=SimpleNamespace(tenant_name="tenant-a"),
        )

    assert exc.value.status_code == 409
    assert "Required tools are missing or inactive" in exc.value.detail


@pytest.mark.asyncio
async def test_enable_skill_registration_provisions_and_invalidates(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = _skill(id="22222222-3333-4444-5555-666666666666", name="account-magazine")

    class _FakeDB:
        async def get_agent_names_by_skill(self, skill_ids: list[str], session=None) -> dict[str, list[str]]:
            return {sid: ["OtherAgent"] for sid in skill_ids}

    async def _get_agent_by_id(_id: str):
        return SimpleNamespace(_db_agent_id="agent-db-id")

    async def _get_database():
        return _FakeDB()

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False, **_kwargs) -> Skill:
        assert include_disabled is True
        return skill

    async def _list_skills(*, db, agent_id: str, include_disabled: bool) -> list[Skill]:  # noqa: ARG001
        assert agent_id == "agent-db-id"
        assert include_disabled is True
        return [skill]

    async def _list_file_entries(self: Skill, _db, **_kwargs) -> list[SkillFileEntry]:  # noqa: ARG001
        return []

    _stub_skill_write(monkeypatch)
    monkeypatch.setattr(skills_endpoint, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(skills_endpoint, "get_active_agent_catalog_entry", _get_agent_by_id)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)
    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    monkeypatch.setattr(Skill, "list_file_entries", _list_file_entries)
    transaction = AsyncMock()
    monkeypatch.setattr(shared_endpoint, "attach_agent_resource_with_required_tools_in_transaction", transaction)
    runtime_cache = AsyncMock()
    monkeypatch.setattr(shared_endpoint, "invalidate_agent_resource_runtime_cache", runtime_cache)
    monkeypatch.setattr(skills_endpoint, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)

    response = _wire(
        await skills_endpoint.update_agent_skill_registration(
            skills_endpoint.ResourceAvailabilityUpdate(enabled=True),
            agent_id="agent-1",
            skill_id=skill.id,
            current_user=SimpleNamespace(tenant_name="tenant-a"),
        )
    )

    transaction.assert_awaited_once()
    runtime_cache.assert_awaited_once_with(
        "agent-db-id",
        tools=True,
        operation="skill enablement",
    )
    assert response["id"] == skill.id
    assert response["agents"] == ["OtherAgent"]


@pytest.mark.asyncio
async def test_disable_skill_registration_404_when_not_assigned(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = _skill(id="22222222-3333-4444-5555-666666666666", name="account-magazine")

    class _FakeDB:
        async def unassign_skill(self, _agent_id: str, _skill_id: str) -> bool:
            return False

    async def _get_agent_by_id(_id: str):
        return SimpleNamespace(_db_agent_id="agent-db-id")

    async def _get_database():
        return _FakeDB()

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False, **_kwargs) -> Skill:
        assert include_disabled is True
        return skill

    _stub_skill_write(monkeypatch)
    monkeypatch.setattr(skills_endpoint, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(skills_endpoint, "get_active_agent_catalog_entry", _get_agent_by_id)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)
    monkeypatch.setattr(
        shared_endpoint,
        "invalidate_agent_resource_runtime_cache",
        AsyncMock(side_effect=AssertionError("nothing changed, nothing to invalidate")),
    )

    with pytest.raises(HTTPException) as exc:
        await skills_endpoint.update_agent_skill_registration(
            skills_endpoint.ResourceAvailabilityUpdate(enabled=False),
            agent_id="agent-1",
            skill_id=skill.id,
            current_user=SimpleNamespace(tenant_name="tenant-a"),
        )

    assert exc.value.status_code == 404
    assert "not assigned" in exc.value.detail


@pytest.mark.asyncio
async def test_delete_skill_invalidates_tenant_runtime_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = build_skill(
        id="33333333-4444-5555-6666-777777777777",
        name="custom-skill",
        description="custom",
        body="",
        frontmatter={},
        created_by_user_id="auth0|user",
    )
    deleted_ids: list[str] = []

    class _FakeDB:
        async def delete_db_skill(self, skill_id: str) -> bool:
            deleted_ids.append(skill_id)
            return True

        async def get_agent_names_by_skill(self, skill_ids: list[str], session=None) -> dict[str, list[str]]:
            return {sid: [] for sid in skill_ids}

    async def _get_database():
        return _FakeDB()

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False, **_kwargs) -> Skill:
        assert include_disabled is True
        return skill

    async def _list_file_entries(self: Skill, _db, **_kwargs) -> list[SkillFileEntry]:  # noqa: ARG001
        return []

    runtime_invalidation = AsyncMock()
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)
    monkeypatch.setattr(Skill, "list_file_entries", _list_file_entries)
    monkeypatch.setattr(skills_endpoint, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)
    monkeypatch.setattr(skills_endpoint, "invalidate_tenant_runtime_caches", runtime_invalidation)
    monkeypatch.setattr(skills_endpoint, "record_audit_event", AsyncMock())
    _patch_admin_lookup(monkeypatch, is_admin=True)

    response = await skills_endpoint.delete_skill(
        id_or_name="custom-skill",
        current_user=SimpleNamespace(
            tenant_name="tenant-a", user_id="auth0|admin", principal_type="user", token_scopes=["agentflow:admin"]
        ),
    )

    assert deleted_ids == [skill.id]
    # Deleting a skill deactivates its catalog row for every attached agent,
    # so cached agent trees across the tenant must be rebuilt.
    runtime_invalidation.assert_awaited_once_with(tools=True, operation="skill deletion")
    assert response.message == "Skill 'custom-skill' deleted."
