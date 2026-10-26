"""Tests for the skill catalog and mutation endpoints."""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace

from fastapi import HTTPException
from pydantic import ValidationError
import pytest
from sqlalchemy.exc import IntegrityError
from starlette.requests import Request

from app.endpoints import skills as skills_endpoint
from framework.skills import Skill
from framework.skills.defaults import (
    DEFAULT_NEW_AGENT_SKILL_NAMES,
    default_skill_ids_for_new_agents,
    skill_id_for,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


@asynccontextmanager
async def _catalog_session():
    yield object()


def _skill(*, id: str, name: str, enabled: bool = True, created_by_user_id: str | None = None) -> Skill:
    return Skill(
        id=id,
        name=name,
        description=f"{name} description",
        body="",
        is_available_in_catalog=enabled,
        created_by_user_id=created_by_user_id,
    )


def _expected_skill_fields(
    skill: Skill,
    *,
    is_admin: bool = False,
    current_user_id: str | None = None,
) -> dict:
    custom = bool(skill.created_by_user_id)
    managed = skill.name == "brand"
    editable = (
        custom
        and not managed
        and (is_admin or (current_user_id is not None and skill.created_by_user_id == current_user_id))
    )
    return {
        "required_tools": sorted(skill.required_tools),
        "available": skill.is_available,
        "available_in_catalog": skill.is_available_in_catalog,
        "registered_to_agent": skill.is_registered_to_agent,
        "origin": "custom" if custom else "system",
        "editable": editable,
        "managed": managed,
        "revision": skill.revision,
        "created_by_user_id": skill.created_by_user_id,
        "created_at": skill.created_at,
        "updated_at": skill.updated_at,
        "default_for_new_agent": skill.id in set(default_skill_ids_for_new_agents()),
    }


def _patch_admin_lookup(monkeypatch: pytest.MonkeyPatch, *, is_admin: bool = False) -> None:
    async def _is_tenant_admin_principal(_current_user, *, detail: str) -> bool:
        return is_admin

    monkeypatch.setattr(skills_endpoint, "is_tenant_admin_principal", _is_tenant_admin_principal)


def _non_admin_user(*, user_id: str = "auth0|user") -> SimpleNamespace:
    return SimpleNamespace(user_id=user_id, tenant_name="tenant-a", principal_type="user")


def _current_user() -> SimpleNamespace:
    return SimpleNamespace(
        user_id="auth0|admin",
        tenant_name="tenant-a",
        principal_type="user",
        token_scopes=("agentflow:admin",),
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

    async def _require_skill_authoring(_current_user) -> None:
        nonlocal guard_calls
        guard_calls += 1

    monkeypatch.setattr(skills_endpoint, "_require_skill_authoring", _require_skill_authoring)

    response = await skills_endpoint.preview_skill_import(
        skills_endpoint.SkillImportPreviewRequest(
            files={
                "support-playbook/SKILL.md": (
                    "---\ndescription: Guide support response workflows.\ntags: [support]\n---\n# Instructions"
                )
            }
        ),
        current_user=_non_admin_user(),
    )

    assert guard_calls == 1
    assert response.name == "support-playbook"
    assert response.tags == ["support"]


def _patch_db(monkeypatch: pytest.MonkeyPatch, agents: dict[str, list[str]]) -> None:
    """Replace ``get_database()`` with a stub whose ``get_agent_names_by_skill``
    returns the supplied mapping (empty list for ids not present)."""

    class _FakeDB:
        async_session_factory = staticmethod(_catalog_session)

        async def get_agent_names_by_skill(self, skill_ids: list[str], session=None) -> dict[str, list[str]]:
            return {sid: list(agents.get(sid, [])) for sid in skill_ids}

    fake = _FakeDB()

    async def _get_database():
        return fake

    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)


@pytest.mark.asyncio
async def test_list_endpoint_populates_agents_per_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    bound = _skill(id=skill_id_for("account-magazine"), name="account-magazine")
    unbound = _skill(id="22222222-3333-4444-5555-666666666666", name="email-drafting")
    multi = _skill(id="33333333-4444-5555-6666-777777777777", name="meeting-recap")

    async def _list_skills(*, db, include_disabled: bool = False, session=None) -> list[Skill]:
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
    _patch_admin_lookup(monkeypatch, is_admin=False)

    response = await skills_endpoint.get_skills(current_user=_current_user())

    assert [r["name"] for r in response] == ["account-magazine", "email-drafting", "meeting-recap"]
    assert response[0]["agents"] == ["AccountAgent"]
    assert response[1]["agents"] == []
    assert response[2]["agents"] == ["MainAgent", "ResearchAgent"]
    assert [item["default_for_new_agent"] for item in response] == [False, False, False]


@pytest.mark.asyncio
async def test_list_endpoint_marks_the_exact_new_agent_skill_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = (
        "brand",
        "goal-management",
        "html-canvas",
        "html-template-registry",
        "motion-html-canvas",
        "podcast-production",
        "report-preparation",
    )
    assert expected == DEFAULT_NEW_AGENT_SKILL_NAMES
    assert default_skill_ids_for_new_agents() == [skill_id_for(name) for name in expected]

    skills = [_skill(id=skill_id_for(name), name=name) for name in (*expected, "meeting-recap")]

    async def _list_skills(*, db, include_disabled: bool = False, session=None) -> list[Skill]:
        return skills

    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    _patch_db(monkeypatch, {})
    _patch_admin_lookup(monkeypatch, is_admin=False)

    response = await skills_endpoint.get_skills(current_user=_current_user())

    assert {item["name"] for item in response if item["default_for_new_agent"]} == set(expected)


@pytest.mark.asyncio
async def test_list_endpoint_can_include_registered_support_files(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = _skill(id="11111111-2222-3333-4444-555555555555", name="account-magazine")

    async def _list_skills(*, db, include_disabled: bool = False, session=None) -> list[Skill]:
        assert include_disabled is False
        return [skill]

    async def _list_skill_file_entries(db, skill_ids: list[str], session=None) -> dict[str, list[dict[str, int | str]]]:
        assert skill_ids == [skill.id]
        return {skill.id: [{"path": "references/voice.md", "size": 42}]}

    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    monkeypatch.setattr(skills_endpoint, "list_skill_file_entries", _list_skill_file_entries)
    _patch_db(monkeypatch, {skill.id: ["MainAgent"]})
    _patch_admin_lookup(monkeypatch, is_admin=False)

    response = await skills_endpoint.get_skills(include_files=True, current_user=_current_user())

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
@pytest.mark.parametrize("skill_count", [1, 7])
async def test_list_endpoint_file_query_count_is_constant(
    monkeypatch: pytest.MonkeyPatch,
    skill_count: int,
) -> None:
    skills = [
        _skill(id=f"{index:08d}-1111-4111-8111-111111111111", name=f"skill-{index:02d}")
        for index in range(1, skill_count + 1)
    ]
    query_counts = {"catalog": 0, "agents": 0, "files": 0}

    class _FakeDB:
        async_session_factory = staticmethod(_catalog_session)

        async def get_agent_names_by_skill(self, skill_ids: list[str], session=None) -> dict[str, list[str]]:
            query_counts["agents"] += 1
            return {skill_id: [] for skill_id in skill_ids}

    async def _get_database() -> _FakeDB:
        return _FakeDB()

    async def _list_skills(*, db: _FakeDB, include_disabled: bool = False, session=None) -> list[Skill]:
        query_counts["catalog"] += 1
        return skills

    async def _list_skill_file_entries(
        db: _FakeDB, skill_ids: list[str], session=None
    ) -> dict[str, list[dict[str, int | str]]]:
        query_counts["files"] += 1
        assert skill_ids == [skill.id for skill in skills]
        return {skill_id: [{"path": "references/guide.md", "size": 8}] for skill_id in skill_ids}

    async def _individual_file_query_must_not_run(self: Skill, db: _FakeDB) -> list[dict]:
        raise AssertionError(f"per-skill file query ran for {self.id}")

    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    monkeypatch.setattr(skills_endpoint, "list_skill_file_entries", _list_skill_file_entries)
    monkeypatch.setattr(Skill, "list_file_entries", _individual_file_query_must_not_run)
    _patch_admin_lookup(monkeypatch, is_admin=False)

    response = await skills_endpoint.get_skills(include_files=True, current_user=_current_user())

    assert len(response) == skill_count
    assert query_counts == {"catalog": 1, "agents": 1, "files": 1}


@pytest.mark.asyncio
async def test_list_endpoint_returns_empty_list_when_no_skills(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _list_skills(*, db, include_disabled: bool = False, session=None) -> list[Skill]:
        assert include_disabled is False
        return []

    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    _patch_db(monkeypatch, {})
    _patch_admin_lookup(monkeypatch, is_admin=False)

    response = await skills_endpoint.get_skills(current_user=_current_user())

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

    async def _list_skills(*, db, include_disabled: bool = False, session=None) -> list[Skill]:
        assert include_disabled is True
        return [disabled]

    monkeypatch.setattr(skills_endpoint, "_require_skill_admin", _require_skill_admin)
    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    _patch_db(monkeypatch, {})
    _patch_admin_lookup(monkeypatch, is_admin=True)

    response = await skills_endpoint.get_skills(
        include_disabled=True,
        current_user=_current_user(),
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
        async_session_factory = staticmethod(_catalog_session)

        async def set_db_skill_available(self, skill_id: str, available: bool):
            set_calls.append((skill_id, available))
            skill.is_available_in_catalog = available
            return {"id": skill_id, "enabled": available}

        async def get_agent_names_by_skill(self, skill_ids: list[str], session=None) -> dict[str, list[str]]:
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

    async def _get_database():
        return SimpleNamespace()

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False) -> Skill:
        assert include_disabled is True
        return system_skill

    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)

    with pytest.raises(HTTPException) as exc:
        await skills_endpoint.update_skill(
            skills_endpoint.SkillUpdateRequest(description="new"),
            id_or_name="system-skill",
            current_user=_current_user(),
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
        async_session_factory = staticmethod(_catalog_session)

        async def update_db_skill(self, skill_id: str, **kwargs):
            update_calls.append({"skill_id": skill_id, **kwargs})
            return {"id": skill_id}

        async def get_agent_names_by_skill(self, skill_ids: list[str], session=None) -> dict[str, list[str]]:
            return {sid: [] for sid in skill_ids}

    async def _require_skill_mutation(_skill, _current_user) -> bool:
        return True

    async def _get_database():
        return _FakeDB()

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False) -> Skill:
        assert include_disabled is True
        return skill

    async def _list_file_entries(self: Skill, _db) -> list[dict]:
        return []

    async def _record_audit_event(**_kwargs) -> None:
        return None

    monkeypatch.setattr(skills_endpoint, "_require_skill_mutation", _require_skill_mutation)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)
    monkeypatch.setattr(skills_endpoint, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)
    monkeypatch.setattr(skills_endpoint, "record_audit_event", _record_audit_event)
    monkeypatch.setattr(Skill, "list_file_entries", _list_file_entries)
    _patch_admin_lookup(monkeypatch, is_admin=True)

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
            "required_tools": None,
            "frontmatter": None,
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

    async def _require_skill_authoring(_current_user) -> None:
        return None

    async def _get_database():
        return _FakeDB()

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False):
        assert include_disabled is True
        return None

    monkeypatch.setattr(skills_endpoint, "_require_skill_authoring", _require_skill_authoring)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)

    with pytest.raises(HTTPException) as exc:
        await skills_endpoint.create_skill(
            skills_endpoint.SkillCreateRequest(name="custom-skill", description="Custom skill"),
            current_user=_non_admin_user(),
            http_request=Request({"type": "http", "headers": []}),
        )

    assert exc.value.status_code == 409
    assert "already exists or was previously deleted" in exc.value.detail


@pytest.mark.asyncio
async def test_create_skill_reraises_non_unique_integrity_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeDB:
        async def create_db_skill(self, **_kwargs):
            raise IntegrityError("INSERT", {}, SimpleNamespace(sqlstate="23503"))

    async def _require_skill_authoring(_current_user) -> None:
        return None

    async def _get_database():
        return _FakeDB()

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False):
        assert include_disabled is True
        return None

    monkeypatch.setattr(skills_endpoint, "_require_skill_authoring", _require_skill_authoring)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)

    with pytest.raises(IntegrityError):
        await skills_endpoint.create_skill(
            skills_endpoint.SkillCreateRequest(name="custom-skill", description="Custom skill"),
            current_user=SimpleNamespace(user_id="auth0|user"),
            http_request=Request({"type": "http", "headers": []}),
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
    monkeypatch.setattr(skills_endpoint, "get_active_agent_catalog_entry", _get_agent_by_id)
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
    monkeypatch.setattr(skills_endpoint, "get_active_agent_catalog_entry", _get_agent_by_id)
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


def _skill_with_required_tools(*, id: str, name: str, required_tools: frozenset[str]) -> Skill:
    return Skill(
        id=id,
        name=name,
        description=f"{name} description",
        body="",
        required_tools=required_tools,
        created_by_user_id="auth0|owner",
    )


@pytest.mark.asyncio
async def test_read_paths_expose_sorted_required_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = _skill_with_required_tools(
        id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        name="research-helper",
        # Deliberately unsorted so the endpoint's stable-diff sort is verified.
        required_tools=frozenset({"search_web", "read_url"}),
    )

    async def _list_skills(*, db, include_disabled: bool = False, session=None) -> list[Skill]:
        return [skill]

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False) -> Skill:
        return skill

    async def _list_file_entries(self: Skill, _db) -> list[dict]:
        return []

    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)
    monkeypatch.setattr(Skill, "list_file_entries", _list_file_entries)
    _patch_db(monkeypatch, {skill.id: ["ResearchAgent"]})
    _patch_admin_lookup(monkeypatch, is_admin=False)

    listed = await skills_endpoint.get_skills(current_user=_current_user())
    detail = await skills_endpoint.get_skill_details(
        id_or_name=skill.name,
        current_user=_current_user(),
    )

    assert listed[0]["required_tools"] == ["read_url", "search_web"]
    assert detail["required_tools"] == ["read_url", "search_web"]
    # Owner is auth0|owner; admin caller is not the owner and not admin → not editable
    assert listed[0]["editable"] is False
    assert detail["editable"] is False


@pytest.mark.asyncio
async def test_read_paths_serialize_empty_required_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = _skill(id="bbbbbbbb-cccc-dddd-eeee-ffffffffffff", name="plain-skill")

    async def _list_skills(*, db, include_disabled: bool = False, session=None) -> list[Skill]:
        return [skill]

    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    _patch_db(monkeypatch, {})
    _patch_admin_lookup(monkeypatch, is_admin=False)

    listed = await skills_endpoint.get_skills(current_user=_current_user())

    assert listed[0]["required_tools"] == []


def test_create_request_accepts_required_tools() -> None:
    request = skills_endpoint.SkillCreateRequest(
        name="custom-skill",
        description="Custom skill",
        required_tools=["a_tool", "b_tool"],
    )
    assert request.required_tools == ["a_tool", "b_tool"]


def test_create_request_accepts_unknown_tool_name() -> None:
    # Format-only policy: a well-formed but not-yet-active tool name is accepted
    # at the write boundary. Existence is enforced at attach/convergence time.
    request = skills_endpoint.SkillCreateRequest(
        name="custom-skill",
        description="Custom skill",
        required_tools=["definitely_not_a_real_tool"],
    )
    assert request.required_tools == ["definitely_not_a_real_tool"]


def test_create_request_rejects_malformed_required_tools() -> None:
    malformed = [
        ["has space"],
        ["dup", "dup"],
        [f"tool_{i}" for i in range(21)],
    ]
    for value in malformed:
        with pytest.raises(ValidationError):
            skills_endpoint.SkillCreateRequest(
                name="custom-skill",
                description="Custom skill",
                required_tools=value,
            )


def test_update_request_allows_required_tools_only_patch() -> None:
    request = skills_endpoint.SkillUpdateRequest(required_tools=["search_web"])
    assert request.required_tools == ["search_web"]


def test_update_request_rejects_malformed_required_tools() -> None:
    with pytest.raises(ValidationError):
        skills_endpoint.SkillUpdateRequest(required_tools=["bad name"])


@pytest.mark.asyncio
async def test_create_skill_forwards_required_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    create_calls: list[dict] = []
    created = _skill_with_required_tools(
        id="cccccccc-dddd-eeee-ffff-000000000000",
        name="custom-skill",
        required_tools=frozenset({"a_tool"}),
    )

    class _FakeDB:
        async_session_factory = staticmethod(_catalog_session)

        async def create_db_skill(self, **kwargs):
            create_calls.append(kwargs)
            return {"id": created.id}

        async def get_agent_names_by_skill(self, skill_ids: list[str], session=None) -> dict[str, list[str]]:
            return {sid: [] for sid in skill_ids}

    fake = _FakeDB()

    async def _require_skill_authoring(_current_user) -> None:
        return None

    async def _get_database():
        return fake

    async def _get_skill(_db, id_or_name: str, *, include_disabled: bool = False):
        return created if id_or_name == created.id else None

    async def _list_file_entries(self: Skill, _db) -> list[dict]:
        return []

    async def _record_audit_event(**_kwargs) -> None:
        return None

    monkeypatch.setattr(skills_endpoint, "_require_skill_authoring", _require_skill_authoring)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)
    monkeypatch.setattr(skills_endpoint, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)
    monkeypatch.setattr(skills_endpoint, "record_audit_event", _record_audit_event)
    monkeypatch.setattr(Skill, "list_file_entries", _list_file_entries)
    _patch_admin_lookup(monkeypatch, is_admin=True)

    await skills_endpoint.create_skill(
        skills_endpoint.SkillCreateRequest(
            name="custom-skill",
            description="Custom skill",
            required_tools=["a_tool"],
        ),
        current_user=_current_user(),
        http_request=Request({"type": "http", "headers": []}),
    )

    assert create_calls[0]["required_tools"] == ["a_tool"]


def _stub_update_convergence(
    monkeypatch: pytest.MonkeyPatch,
    *,
    skill: Skill,
    agent_ids: list[str],
    attach: object,
) -> list[dict]:
    """Wire ``update_skill`` deps for convergence tests; return captured update kwargs."""
    update_calls: list[dict] = []

    class _FakeDB:
        async_session_factory = staticmethod(_catalog_session)

        async def update_db_skill(self, skill_id: str, **kwargs):
            update_calls.append({"skill_id": skill_id, **kwargs})
            return {"id": skill_id}

        async def get_agent_names_by_skill(self, skill_ids: list[str], session=None) -> dict[str, list[str]]:
            return {sid: [] for sid in skill_ids}

        async def get_agent_ids_by_skill(self, skill_ids: list[str]) -> list[str]:
            return list(agent_ids)

    async def _require_skill_mutation(_skill, _current_user) -> bool:
        return True

    async def _get_database():
        return _FakeDB()

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False) -> Skill:
        return skill

    async def _list_file_entries(self: Skill, _db) -> list[dict]:
        return []

    async def _record_audit_event(**_kwargs) -> None:
        return None

    async def _invalidate_runtime(**_kwargs) -> None:
        return None

    monkeypatch.setattr(skills_endpoint, "_require_skill_mutation", _require_skill_mutation)
    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)
    monkeypatch.setattr(skills_endpoint, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)
    monkeypatch.setattr(skills_endpoint, "invalidate_tenant_runtime_caches", _invalidate_runtime)
    monkeypatch.setattr(skills_endpoint, "record_audit_event", _record_audit_event)
    monkeypatch.setattr(skills_endpoint, "attach_agent_resource_with_required_tools", attach)
    monkeypatch.setattr(Skill, "list_file_entries", _list_file_entries)
    _patch_admin_lookup(monkeypatch, is_admin=True)
    return update_calls


@pytest.mark.asyncio
async def test_update_required_tools_reconverges_attached_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = _skill_with_required_tools(
        id="dddddddd-eeee-ffff-0000-111111111111",
        name="custom-skill",
        required_tools=frozenset(),
    )
    attach_calls: list[dict] = []

    async def _attach(_db, agent_db_id: str, **kwargs) -> None:
        attach_calls.append({"agent_db_id": agent_db_id, **kwargs})

    update_calls = _stub_update_convergence(monkeypatch, skill=skill, agent_ids=["agent-1", "agent-2"], attach=_attach)

    await skills_endpoint.update_skill(
        skills_endpoint.SkillUpdateRequest(required_tools=["search_web"]),
        id_or_name="custom-skill",
        current_user=_current_user(),
    )

    assert update_calls[0]["required_tools"] == ["search_web"]
    assert [call["agent_db_id"] for call in attach_calls] == ["agent-1", "agent-2"]
    assert all(call["resource_type"] == "skill" and call["resource_id"] == skill.id for call in attach_calls)


@pytest.mark.asyncio
async def test_update_required_tools_noop_still_reconverges(monkeypatch: pytest.MonkeyPatch) -> None:
    # A same-value ``required_tools`` update still re-runs convergence (idempotent),
    # so the activate-then-retry flow converges holding agents even when the stored
    # value is unchanged. Convergence is a safe no-op when agents already hold the tools.
    skill = _skill_with_required_tools(
        id="eeeeeeee-ffff-0000-1111-222222222222",
        name="custom-skill",
        required_tools=frozenset({"search_web"}),
    )
    attach_calls: list[dict] = []

    async def _attach(_db, agent_db_id: str, **kwargs) -> None:
        attach_calls.append({"agent_db_id": agent_db_id, **kwargs})

    _stub_update_convergence(monkeypatch, skill=skill, agent_ids=["agent-1", "agent-2"], attach=_attach)

    # Same set (order-insensitive) as stored → convergence still runs for holding agents.
    await skills_endpoint.update_skill(
        skills_endpoint.SkillUpdateRequest(required_tools=["search_web"]),
        id_or_name="custom-skill",
        current_user=_current_user(),
    )

    assert [call["agent_db_id"] for call in attach_calls] == ["agent-1", "agent-2"]
    assert all(call["resource_type"] == "skill" and call["resource_id"] == skill.id for call in attach_calls)


@pytest.mark.asyncio
async def test_update_without_required_tools_skips_reconvergence(monkeypatch: pytest.MonkeyPatch) -> None:
    # ``required_tools`` absent from the request body (``None``) asserts nothing about
    # the tool set, so convergence must not run.
    skill = _skill_with_required_tools(
        id="eeeeeeee-ffff-0000-1111-333333333333",
        name="custom-skill",
        required_tools=frozenset({"search_web"}),
    )

    async def _attach(_db, _agent_db_id: str, **_kwargs) -> None:
        raise AssertionError("convergence must not run when required_tools is absent from the request")

    _stub_update_convergence(monkeypatch, skill=skill, agent_ids=["agent-1"], attach=_attach)

    await skills_endpoint.update_skill(
        skills_endpoint.SkillUpdateRequest(description="new description"),
        id_or_name="custom-skill",
        current_user=_current_user(),
    )


@pytest.mark.asyncio
async def test_update_required_tools_propagates_missing_tool_conflict(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = _skill_with_required_tools(
        id="ffffffff-0000-1111-2222-333333333333",
        name="custom-skill",
        required_tools=frozenset(),
    )

    async def _attach(_db, _agent_db_id: str, **_kwargs) -> None:
        raise HTTPException(status_code=409, detail="Required tools are missing or inactive: search_web")

    _stub_update_convergence(monkeypatch, skill=skill, agent_ids=["agent-1"], attach=_attach)

    with pytest.raises(HTTPException) as exc:
        await skills_endpoint.update_skill(
            skills_endpoint.SkillUpdateRequest(required_tools=["search_web"]),
            id_or_name="custom-skill",
            current_user=_current_user(),
        )

    assert exc.value.status_code == 409
    assert "missing or inactive" in exc.value.detail


@pytest.mark.asyncio
async def test_update_required_tools_invalidates_caches_when_convergence_conflicts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The skill row is persisted before convergence runs, so even when convergence
    # raises a 409 (a holding agent is missing an inactive required tool) the
    # tenant-scoped prompt-block cache and runtime tool cache MUST still be
    # invalidated — otherwise the stale ``available_skills`` catalog keeps serving
    # the pre-update state. The 409 must still propagate to the caller.
    skill = _skill_with_required_tools(
        id="ffffffff-0000-1111-2222-444444444444",
        name="custom-skill",
        required_tools=frozenset(),
    )

    async def _attach(_db, _agent_db_id: str, **_kwargs) -> None:
        raise HTTPException(status_code=409, detail="Required tools are missing or inactive: search_web")

    _stub_update_convergence(monkeypatch, skill=skill, agent_ids=["agent-1"], attach=_attach)

    prompt_cache_calls: list[str] = []
    runtime_cache_calls: list[dict] = []

    def _invalidate_prompt(tenant: str) -> None:
        prompt_cache_calls.append(tenant)

    async def _invalidate_runtime(**kwargs) -> None:
        runtime_cache_calls.append(kwargs)

    monkeypatch.setattr(skills_endpoint, "invalidate_tenant_prompt_block_cache", _invalidate_prompt)
    monkeypatch.setattr(skills_endpoint, "invalidate_tenant_runtime_caches", _invalidate_runtime)

    with pytest.raises(HTTPException) as exc:
        await skills_endpoint.update_skill(
            skills_endpoint.SkillUpdateRequest(required_tools=["search_web"]),
            id_or_name="custom-skill",
            current_user=_current_user(),
        )

    assert exc.value.status_code == 409
    assert prompt_cache_calls, "prompt-block cache must be invalidated even when convergence 409s"
    assert runtime_cache_calls and runtime_cache_calls[0].get("tools") is True, (
        "runtime tool cache must be invalidated even when convergence 409s"
    )


@pytest.mark.asyncio
async def test_list_marks_editable_only_for_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    owned = _skill(
        id="cccccccc-dddd-eeee-ffff-000000000001",
        name="owned-skill",
        created_by_user_id="auth0|owner",
    )
    other = _skill(
        id="cccccccc-dddd-eeee-ffff-000000000002",
        name="other-skill",
        created_by_user_id="auth0|other",
    )

    async def _list_skills(*, db, include_disabled: bool = False, session=None) -> list[Skill]:
        return [owned, other]

    monkeypatch.setattr(skills_endpoint, "list_skills", _list_skills)
    _patch_db(monkeypatch, {})

    _patch_admin_lookup(monkeypatch, is_admin=False)
    owner_list = await skills_endpoint.get_skills(current_user=_non_admin_user(user_id="auth0|owner"))
    assert owner_list[0]["editable"] is False
    assert owner_list[1]["editable"] is False

    _patch_admin_lookup(monkeypatch, is_admin=True)
    admin_list = await skills_endpoint.get_skills(current_user=_current_user())
    assert admin_list[0]["editable"] is True
    assert admin_list[1]["editable"] is True

    machine_list = await skills_endpoint.get_skills(
        current_user=SimpleNamespace(
            user_id="machine-client",
            principal_type="machine",
            token_scopes=[],
        )
    )
    assert all(item["editable"] is False for item in machine_list)


@pytest.mark.asyncio
async def test_creator_cannot_update_or_delete_own_skill_without_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = _skill(
        id="dddddddd-eeee-ffff-0000-111111111112",
        name="owned-skill",
        created_by_user_id="auth0|owner",
    )
    update_calls: list[dict] = []
    delete_calls: list[str] = []

    class _FakeDB:
        async_session_factory = staticmethod(_catalog_session)

        async def update_db_skill(self, skill_id: str, **kwargs):
            update_calls.append({"skill_id": skill_id, **kwargs})
            return {"id": skill_id}

        async def delete_db_skill(self, skill_id: str) -> None:
            delete_calls.append(skill_id)

        async def get_agent_names_by_skill(self, skill_ids: list[str], session=None) -> dict[str, list[str]]:
            return {sid: [] for sid in skill_ids}

    async def _get_database():
        return _FakeDB()

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False) -> Skill:
        return skill

    async def _list_file_entries(self: Skill, _db) -> list[dict]:
        return []

    async def _record_audit_event(**_kwargs) -> None:
        return None

    async def _is_admin(_current_user, *, detail: str) -> bool:
        return False

    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)
    monkeypatch.setattr(skills_endpoint, "is_tenant_admin_principal", _is_admin)
    monkeypatch.setattr(skills_endpoint, "invalidate_tenant_prompt_block_cache", lambda _tenant: None)

    async def _invalidate_runtime(**_kwargs) -> None:
        return None

    monkeypatch.setattr(skills_endpoint, "invalidate_tenant_runtime_caches", _invalidate_runtime)
    monkeypatch.setattr(skills_endpoint, "record_audit_event", _record_audit_event)
    monkeypatch.setattr(Skill, "list_file_entries", _list_file_entries)

    owner = _non_admin_user(user_id="auth0|owner")
    with pytest.raises(HTTPException) as exc:
        await skills_endpoint.update_skill(
            skills_endpoint.SkillUpdateRequest(description="updated by owner"),
            id_or_name=skill.name,
            current_user=owner,
        )
    assert exc.value.status_code == 403

    with pytest.raises(HTTPException) as exc:
        await skills_endpoint.delete_skill(id_or_name=skill.name, current_user=owner)
    assert exc.value.status_code == 403
    assert update_calls == []
    assert delete_calls == []


@pytest.mark.asyncio
async def test_non_owner_non_admin_cannot_mutate_skill(monkeypatch: pytest.MonkeyPatch) -> None:
    skill = _skill(
        id="eeeeeeee-ffff-0000-1111-222222222222",
        name="owned-skill",
        created_by_user_id="auth0|owner",
    )

    async def _get_database():
        return SimpleNamespace()

    async def _get_skill(_db, _id_or_name: str, *, include_disabled: bool = False) -> Skill:
        return skill

    async def _is_admin(_current_user, *, detail: str) -> bool:
        return False

    monkeypatch.setattr(skills_endpoint, "get_database", _get_database)
    monkeypatch.setattr(skills_endpoint, "get_skill", _get_skill)
    monkeypatch.setattr(skills_endpoint, "is_tenant_admin_principal", _is_admin)

    with pytest.raises(HTTPException) as exc:
        await skills_endpoint.update_skill(
            skills_endpoint.SkillUpdateRequest(description="nope"),
            id_or_name=skill.name,
            current_user=_non_admin_user(user_id="auth0|other"),
        )
    assert exc.value.status_code == 403

    with pytest.raises(HTTPException) as delete_exc:
        await skills_endpoint.delete_skill(
            id_or_name=skill.name,
            current_user=_non_admin_user(user_id="auth0|other"),
        )
    assert delete_exc.value.status_code == 403


@pytest.mark.asyncio
async def test_non_admin_cannot_toggle_skill_availability(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _require_skill_write(_current_user) -> None:
        raise HTTPException(status_code=403, detail="Tenant admin permission required for skill changes.")

    monkeypatch.setattr(skills_endpoint, "_require_skill_write", _require_skill_write)

    with pytest.raises(HTTPException) as exc:
        await skills_endpoint.update_skill_availability(
            skills_endpoint.SkillAvailabilityUpdate(enabled=False),
            id_or_name="owned-skill",
            current_user=_non_admin_user(),
        )
    assert exc.value.status_code == 403
