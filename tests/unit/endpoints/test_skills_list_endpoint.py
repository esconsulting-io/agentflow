"""Tests for the skill catalog and mutation endpoints."""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import HTTPException
from pydantic import ValidationError
import pytest
from sqlalchemy.exc import IntegrityError

from app.endpoints import skills as skills_endpoint
from framework.skills import Skill

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _skill(*, id: str, name: str, enabled: bool = True, created_by_user_id: str | None = None) -> Skill:
    return Skill(
        id=id,
        name=name,
        description=f"{name} description",
        body="",
        is_available_in_catalog=enabled,
        created_by_user_id=created_by_user_id,
    )


def _expected_skill_fields(skill: Skill) -> dict:
    custom = bool(skill.created_by_user_id)
    managed = skill.name == "brand"
    return {
        "available": skill.is_available,
        "available_in_catalog": skill.is_available_in_catalog,
        "registered_to_agent": skill.is_registered_to_agent,
        "origin": "custom" if custom else "system",
        "editable": custom and not managed,
        "managed": managed,
        "revision": skill.revision,
        "created_by_user_id": skill.created_by_user_id,
        "created_at": skill.created_at,
        "updated_at": skill.updated_at,
    }


def _current_user() -> SimpleNamespace:
    return SimpleNamespace(
        user_id="auth0|admin",
        tenant_name="tenant-a",
        principal_type="user",
    )


def test_skill_update_request_rejects_revision_only_noop():
    with pytest.raises(ValueError, match="At least one skill field change"):
        skills_endpoint.SkillUpdateRequest(expected_revision=3)


def test_skill_update_request_rejects_empty_file_noop():
    with pytest.raises(ValueError, match="At least one skill field change"):
        skills_endpoint.SkillUpdateRequest(files={}, delete_files=[])


@pytest.mark.asyncio
async def test_skill_import_preview_parses_without_persisting(monkeypatch: pytest.MonkeyPatch) -> None:
    guard_calls = 0

    async def _require_skill_write(_current_user) -> None:
        nonlocal guard_calls
        guard_calls += 1

    monkeypatch.setattr(skills_endpoint, "_require_skill_write", _require_skill_write)

    response = await skills_endpoint.preview_skill_import(
        skills_endpoint.SkillImportPreviewRequest(
            files={
                "support-playbook/SKILL.md": (
                    "---\ndescription: Guide support response workflows.\ntags: [support]\n---\n# Instructions"
                )
            }
        ),
        current_user=SimpleNamespace(),
    )

    assert guard_calls == 1
    assert response.name == "support-playbook"
    assert response.tags == ["support"]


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
    unbound = _skill(id="22222222-3333-4444-5555-666666666666", name="email-drafting")
    multi = _skill(id="33333333-4444-5555-6666-777777777777", name="meeting-recap")

    async def _list_skills(*, db, include_disabled: bool = False) -> list[Skill]:
        assert include_disabled is False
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

    assert [r["name"] for r in response] == ["account-magazine", "email-drafting", "meeting-recap"]
    assert response[0]["agents"] == ["AccountAgent"]
    assert response[1]["agents"] == []
    assert response[2]["agents"] == ["MainAgent", "ResearchAgent"]


@pytest.mark.asyncio
async def test_list_endpoint_can_include_registered_support_files(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = _skill(id="11111111-2222-3333-4444-555555555555", name="account-magazine")

    async def _list_skills(*, db, include_disabled: bool = False) -> list[Skill]:
        assert include_disabled is False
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
            **_expected_skill_fields(skill),
            "agents": ["MainAgent"],
            "files": [{"path": "references/voice.md", "size": 42}],
        }
    ]


@pytest.mark.asyncio
async def test_list_endpoint_returns_empty_list_when_no_skills(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _list_skills(*, db, include_disabled: bool = False) -> list[Skill]:
        assert include_disabled is False
        return []

    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    _patch_db(monkeypatch, {})

    response = await skills_endpoint.get_skills()

    assert response == []


@pytest.mark.asyncio
async def test_list_endpoint_passes_include_disabled_after_admin_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    disabled = _skill(
        id="44444444-5555-6666-7777-888888888888",
        name="disabled-skill",
        enabled=False,
    )
    admin_checks = 0

    async def _require_skill_admin(_current_user) -> None:
        nonlocal admin_checks
        admin_checks += 1

    async def _list_skills(*, db, include_disabled: bool = False) -> list[Skill]:
        assert include_disabled is True
        return [disabled]

    monkeypatch.setattr(skills_endpoint, "_require_skill_admin", _require_skill_admin)
    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    _patch_db(monkeypatch, {})

    response = await skills_endpoint.get_skills(
        include_disabled=True,
        current_user=SimpleNamespace(),
    )

    assert admin_checks == 1
    assert response[0]["name"] == "disabled-skill"
    assert response[0]["available"] is False
    assert response[0]["available_in_catalog"] is False


@pytest.mark.asyncio
async def test_update_skill_availability_toggles_catalog_row(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = _skill(
        id="55555555-6666-7777-8888-999999999999",
        name="custom-skill",
        created_by_user_id="auth0|user",
    )
    set_calls: list[tuple[str, bool]] = []

    class _FakeDB:
        async def set_db_skill_available(self, skill_id: str, available: bool):
            set_calls.append((skill_id, available))
            skill.is_available_in_catalog = available
            return {"id": skill_id, "enabled": available}

        async def get_agent_names_by_skill(self, skill_ids: list[str]) -> dict[str, list[str]]:
            return {sid: [] for sid in skill_ids}

    async def _get_database():
        return _FakeDB()

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False) -> Skill:
        assert include_disabled is True
        return skill

    async def _require_skill_write(_current_user) -> None:
        return None

    async def _list_file_entries(self: Skill, _db) -> list[dict]:
        return []

    async def _record_audit_event(**_kwargs) -> None:
        return None

    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)
    monkeypatch.setattr(skills_endpoint, "_require_skill_write", _require_skill_write)
    monkeypatch.setattr(skills_endpoint, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)
    monkeypatch.setattr(skills_endpoint, "record_audit_event", _record_audit_event)
    monkeypatch.setattr(Skill, "list_file_entries", _list_file_entries)

    response = await skills_endpoint.update_skill_availability(
        skills_endpoint.SkillAvailabilityUpdate(enabled=False),
        id_or_name="custom-skill",
        current_user=_current_user(),
    )

    assert set_calls == [(skill.id, False)]
    assert response["available_in_catalog"] is False
    assert response["available"] is False


@pytest.mark.asyncio
async def test_system_skill_update_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    system_skill = _skill(id="66666666-7777-8888-9999-aaaaaaaaaaaa", name="system-skill")

    async def _require_skill_write(_current_user) -> None:
        return None

    async def _get_database():
        return SimpleNamespace()

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False) -> Skill:
        assert include_disabled is True
        return system_skill

    monkeypatch.setattr(skills_endpoint, "_require_skill_write", _require_skill_write)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)

    with pytest.raises(HTTPException) as exc:
        await skills_endpoint.update_skill(
            skills_endpoint.SkillUpdateRequest(description="new"),
            id_or_name="system-skill",
            current_user=SimpleNamespace(),
        )

    assert exc.value.status_code == 409
    assert "system-managed" in exc.value.detail


@pytest.mark.asyncio
async def test_update_skill_upserts_and_deletes_support_files_explicitly(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = _skill(
        id="99999999-aaaa-bbbb-cccc-dddddddddddd",
        name="custom-skill",
        created_by_user_id="auth0|owner",
    )
    update_calls: list[dict] = []

    class _FakeDB:
        async def update_db_skill(self, skill_id: str, **kwargs):
            update_calls.append({"skill_id": skill_id, **kwargs})
            return {"id": skill_id}

        async def get_agent_names_by_skill(self, skill_ids: list[str]) -> dict[str, list[str]]:
            return {sid: [] for sid in skill_ids}

    async def _require_skill_write(_current_user) -> None:
        return None

    async def _get_database():
        return _FakeDB()

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False) -> Skill:
        assert include_disabled is True
        return skill

    async def _list_file_entries(self: Skill, _db) -> list[dict]:
        return []

    async def _record_audit_event(**_kwargs) -> None:
        return None

    monkeypatch.setattr(skills_endpoint, "_require_skill_write", _require_skill_write)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)
    monkeypatch.setattr(skills_endpoint, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)
    monkeypatch.setattr(skills_endpoint, "record_audit_event", _record_audit_event)
    monkeypatch.setattr(Skill, "list_file_entries", _list_file_entries)

    response = await skills_endpoint.update_skill(
        skills_endpoint.SkillUpdateRequest(
            files={"references/new.md": "new content"},
            delete_files=["references/old.md"],
        ),
        id_or_name="custom-skill",
        current_user=_current_user(),
    )

    assert update_calls == [
        {
            "skill_id": skill.id,
            "description": None,
            "body": None,
            "tags": None,
            "upsert_files": {"references/new.md": "new content"},
            "delete_file_paths": ["references/old.md"],
            "expected_revision": None,
        }
    ]
    assert response["name"] == "custom-skill"


@pytest.mark.asyncio
async def test_create_skill_returns_conflict_when_name_is_reserved_by_deleted_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeDB:
        async def create_db_skill(self, **_kwargs):
            raise IntegrityError("INSERT", {}, SimpleNamespace(sqlstate="23505"))

    async def _require_skill_write(_current_user) -> None:
        return None

    async def _get_database():
        return _FakeDB()

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False):
        assert include_disabled is True
        return None

    monkeypatch.setattr(skills_endpoint, "_require_skill_write", _require_skill_write)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)

    with pytest.raises(HTTPException) as exc:
        await skills_endpoint.create_skill(
            skills_endpoint.SkillCreateRequest(name="custom-skill", description="Custom skill"),
            current_user=SimpleNamespace(user_id="auth0|user"),
        )

    assert exc.value.status_code == 409
    assert "already exists or was previously deleted" in exc.value.detail


@pytest.mark.asyncio
async def test_create_skill_reraises_non_unique_integrity_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeDB:
        async def create_db_skill(self, **_kwargs):
            raise IntegrityError("INSERT", {}, SimpleNamespace(sqlstate="23503"))

    async def _require_skill_write(_current_user) -> None:
        return None

    async def _get_database():
        return _FakeDB()

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False):
        assert include_disabled is True
        return None

    monkeypatch.setattr(skills_endpoint, "_require_skill_write", _require_skill_write)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)

    with pytest.raises(IntegrityError):
        await skills_endpoint.create_skill(
            skills_endpoint.SkillCreateRequest(name="custom-skill", description="Custom skill"),
            current_user=SimpleNamespace(user_id="auth0|user"),
        )


@pytest.mark.asyncio
async def test_agent_skill_availability_rejects_globally_disabled_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    disabled = _skill(id="77777777-8888-9999-aaaa-bbbbbbbbbbbb", name="disabled-skill", enabled=False)

    async def _require_skill_write(_current_user) -> None:
        return None

    async def _get_agent_by_id(_id: str):
        return SimpleNamespace(_db_agent_id="agent-db-id")

    async def _get_database():
        return SimpleNamespace()

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False) -> Skill:
        assert include_disabled is True
        return disabled

    monkeypatch.setattr(skills_endpoint, "_require_skill_write", _require_skill_write)
    monkeypatch.setattr(skills_endpoint, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)

    with pytest.raises(HTTPException) as exc:
        await skills_endpoint.update_agent_skill_registration(
            skills_endpoint.SkillRegistrationUpdate(enabled=True),
            id="agent-1",
            skill_id=disabled.id,
            current_user=SimpleNamespace(),
        )

    assert exc.value.status_code == 409
    assert "unavailable in the catalog" in exc.value.detail


@pytest.mark.asyncio
async def test_detach_skill_resolves_name_before_updating_junction(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = _skill(id="88888888-9999-aaaa-bbbb-cccccccccccc", name="custom-skill")
    unassign_calls: list[tuple[str, str]] = []

    class _FakeDB:
        async def unassign_skill(self, agent_id: str, skill_id: str) -> bool:
            unassign_calls.append((agent_id, skill_id))
            return True

    async def _require_skill_write(_current_user) -> None:
        return None

    async def _get_agent_by_id(_id: str):
        return SimpleNamespace(_db_agent_id="agent-db-id")

    async def _get_database():
        return _FakeDB()

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False) -> Skill:
        assert _id_or_name == "custom-skill"
        assert include_disabled is True
        return skill

    monkeypatch.setattr(skills_endpoint, "_require_skill_write", _require_skill_write)
    monkeypatch.setattr(skills_endpoint, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)
    monkeypatch.setattr(skills_endpoint, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)

    response = await skills_endpoint.detach_skill_from_agent(
        id="agent-1",
        skill_id="custom-skill",
        current_user=SimpleNamespace(tenant_name="tenant-a"),
    )

    assert unassign_calls == [("agent-db-id", skill.id)]
    assert response.message == "Skill 'custom-skill' detached from agent 'agent-1'"


def test_skill_files_reject_non_relative_support_paths() -> None:
    bad_paths = [
        "../secret.md",
        "references/SKILL.md",
    ]
    for path in bad_paths:
        with pytest.raises(ValidationError):
            skills_endpoint.SkillCreateRequest(
                name="custom-skill",
                description="Custom skill",
                files={path: "nope"},
            )
