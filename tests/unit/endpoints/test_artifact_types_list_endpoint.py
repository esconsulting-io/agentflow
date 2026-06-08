"""Tests for ``GET /artifact-types`` — the catalog list payload.

Mirrors ``test_skills_list_endpoint.py``: the SPA's Artifact Types
settings surface needs an "Agents" column populated from the
``agent_artifacts`` junction joined to ``agents``. Names must arrive
sorted, with an empty list for unbound types.
"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import HTTPException
from pydantic import ValidationError
import pytest
from sqlalchemy.exc import IntegrityError

from app.endpoints import artifact_types as artifact_types_endpoint
from framework.artifacts import Artifact

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def _spec(
    *,
    id: str,
    name: str,
    actions: dict[str, str | None] | None = None,
    enabled: bool = True,
    created_by_user_id: str | None = None,
) -> Artifact:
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
        is_available_in_catalog=enabled,
        created_by_user_id=created_by_user_id,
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

    async def _list_artifacts(*, db, include_disabled: bool = False) -> list[Artifact]:
        assert include_disabled is False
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

    async def _list_artifacts(*, db, include_disabled: bool = False) -> list[Artifact]:
        assert include_disabled is False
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

    async def _list_artifacts(*, db, include_disabled: bool = False) -> list[Artifact]:
        assert include_disabled is False
        return [backend_routed]

    monkeypatch.setattr(artifact_types_endpoint, "list_artifacts", _list_artifacts)
    _patch_db(monkeypatch, {})

    response = await artifact_types_endpoint.get_artifact_types()

    assert response[0]["actions"] == {"automation_created": None}
    assert response[0]["state_actions"] == {"automation_created": None}
    assert "deleted" not in response[0]["action_names"]


@pytest.mark.asyncio
async def test_list_endpoint_returns_empty_list_when_no_artifact_types(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _list_artifacts(*, db, include_disabled: bool = False) -> list[Artifact]:
        assert include_disabled is False
        return []

    monkeypatch.setattr(artifact_types_endpoint, "list_artifacts", _list_artifacts)
    _patch_db(monkeypatch, {})

    response = await artifact_types_endpoint.get_artifact_types()

    assert response == []


@pytest.mark.asyncio
async def test_detail_endpoint_includes_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", name="tasks_table")

    async def _get_artifact(_db, _id_or_name: str, *, include_disabled: bool = False) -> Artifact:
        assert include_disabled is False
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


@pytest.mark.asyncio
async def test_list_endpoint_passes_include_disabled_after_admin_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    disabled = _spec(
        id="66666666-7777-8888-9999-aaaaaaaaaaaa",
        name="disabled_artifact",
        enabled=False,
    )
    admin_checks = 0

    async def _require_artifact_type_admin(_current_user) -> None:
        nonlocal admin_checks
        admin_checks += 1

    async def _list_artifacts(*, db, include_disabled: bool = False) -> list[Artifact]:
        assert include_disabled is True
        return [disabled]

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_admin", _require_artifact_type_admin)
    monkeypatch.setattr(artifact_types_endpoint, "list_artifacts", _list_artifacts)
    _patch_db(monkeypatch, {})

    response = await artifact_types_endpoint.get_artifact_types(
        include_disabled=True,
        current_user=SimpleNamespace(),
    )

    assert admin_checks == 1
    assert response[0]["name"] == "disabled_artifact"
    assert response[0]["available"] is False
    assert response[0]["available_in_catalog"] is False


@pytest.mark.asyncio
async def test_update_artifact_type_availability_toggles_catalog_row(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact_id = "77777777-8888-9999-aaaa-bbbbbbbbbbbb"
    enabled_state = True
    set_calls: list[tuple[str, bool]] = []

    class _FakeDB:
        async def set_db_artifact_available(self, row_id: str, available: bool):
            nonlocal enabled_state
            set_calls.append((row_id, available))
            enabled_state = available
            return {"id": row_id, "enabled": available}

        async def get_agent_names_by_artifact(self, ids: list[str]) -> dict[str, list[str]]:
            return {row_id: [] for row_id in ids}

    async def _get_database():
        return _FakeDB()

    async def _get_artifact(_db, _id_or_name: str, *, include_disabled: bool = False) -> Artifact:
        assert include_disabled is True
        return _spec(
            id=artifact_id,
            name="custom_artifact",
            enabled=enabled_state,
            created_by_user_id="auth0|user",
        )

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "_invalidate_artifact_catalog_caches", lambda _tenant: None)

    response = await artifact_types_endpoint.update_artifact_type_availability(
        artifact_types_endpoint.ArtifactTypeAvailabilityUpdate(enabled=False),
        id_or_name="custom_artifact",
        current_user=SimpleNamespace(tenant_name="tenant-a"),
    )

    assert set_calls == [(artifact_id, False)]
    assert response["available_in_catalog"] is False
    assert response["available"] is False


@pytest.mark.asyncio
async def test_system_artifact_type_update_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    system_spec = _spec(id="88888888-9999-aaaa-bbbb-cccccccccccc", name="system_artifact")

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_database():
        return SimpleNamespace()

    async def _get_artifact(_db, _id_or_name: str, *, include_disabled: bool = False) -> Artifact:
        assert include_disabled is True
        return system_spec

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)

    with pytest.raises(HTTPException) as exc:
        await artifact_types_endpoint.update_artifact_type(
            artifact_types_endpoint.ArtifactTypeUpdateRequest(description="new"),
            id_or_name="system_artifact",
            current_user=SimpleNamespace(),
        )

    assert exc.value.status_code == 409
    assert "system-managed" in exc.value.detail


@pytest.mark.asyncio
async def test_create_artifact_type_returns_conflict_when_name_is_reserved_by_deleted_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeDB:
        async def create_db_artifact(self, **_kwargs):
            raise IntegrityError("INSERT", {}, SimpleNamespace(sqlstate="23505"))

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_database():
        return _FakeDB()

    async def _get_artifact(_db, _id_or_name: str, *, include_disabled: bool = False):
        assert include_disabled is True
        return None

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)

    with pytest.raises(HTTPException) as exc:
        await artifact_types_endpoint.create_artifact_type(
            artifact_types_endpoint.ArtifactTypeCreateRequest(
                name="custom_artifact",
                description="Custom artifact",
                label="Custom artifact",
            ),
            current_user=SimpleNamespace(auth0_user_id="auth0|user"),
        )

    assert exc.value.status_code == 409
    assert "already exists or was previously deleted" in exc.value.detail


@pytest.mark.asyncio
async def test_create_artifact_type_reraises_non_unique_integrity_error(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeDB:
        async def create_db_artifact(self, **_kwargs):
            raise IntegrityError("INSERT", {}, SimpleNamespace(sqlstate="23503"))

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_database():
        return _FakeDB()

    async def _get_artifact(_db, _id_or_name: str, *, include_disabled: bool = False):
        assert include_disabled is True
        return None

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)

    with pytest.raises(IntegrityError):
        await artifact_types_endpoint.create_artifact_type(
            artifact_types_endpoint.ArtifactTypeCreateRequest(
                name="custom_artifact",
                description="Custom artifact",
                label="Custom artifact",
            ),
            current_user=SimpleNamespace(auth0_user_id="auth0|user"),
        )


@pytest.mark.asyncio
async def test_agent_artifact_availability_rejects_globally_disabled_type(monkeypatch: pytest.MonkeyPatch) -> None:
    disabled = _spec(
        id="99999999-aaaa-bbbb-cccc-dddddddddddd",
        name="disabled_artifact",
        enabled=False,
    )

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_agent_by_id(_id: str):
        return SimpleNamespace(_db_agent_id="agent-db-id")

    async def _get_database():
        return SimpleNamespace()

    async def _get_artifact(_db, _id_or_name: str, *, include_disabled: bool = False) -> Artifact:
        assert include_disabled is True
        return disabled

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)

    with pytest.raises(HTTPException) as exc:
        await artifact_types_endpoint.update_agent_artifact_registration(
            artifact_types_endpoint.ArtifactTypeRegistrationUpdate(enabled=True),
            id="agent-1",
            artifact_id=disabled.id,
            current_user=SimpleNamespace(),
        )

    assert exc.value.status_code == 409
    assert "unavailable in the catalog" in exc.value.detail


@pytest.mark.asyncio
async def test_detach_artifact_resolves_name_before_updating_junction(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", name="custom_artifact")
    unassign_calls: list[tuple[str, str]] = []

    class _FakeDB:
        async def unassign_artifact(self, agent_id: str, artifact_id: str) -> bool:
            unassign_calls.append((agent_id, artifact_id))
            return True

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_agent_by_id(_id: str):
        return SimpleNamespace(_db_agent_id="agent-db-id")

    async def _get_database():
        return _FakeDB()

    async def _get_artifact(_db, _id_or_name: str, *, include_disabled: bool = False) -> Artifact:
        assert _id_or_name == "custom_artifact"
        assert include_disabled is True
        return spec

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setattr(artifact_types_endpoint, "_invalidate_artifact_catalog_caches", lambda _tenant: None)

    response = await artifact_types_endpoint.detach_artifact_from_agent(
        id="agent-1",
        artifact_id="custom_artifact",
        current_user=SimpleNamespace(tenant_name="tenant-a"),
    )

    assert unassign_calls == [("agent-db-id", spec.id)]
    assert response.message == "Artifact type 'custom_artifact' detached from agent 'agent-1'"


def test_artifact_type_requests_reject_db_overflow_fields() -> None:
    with pytest.raises(ValidationError):
        artifact_types_endpoint.ArtifactTypeCreateRequest(
            name="custom_artifact",
            description="Custom artifact",
            label="Custom artifact",
            icon="x" * 101,
        )

    with pytest.raises(ValidationError):
        artifact_types_endpoint.ArtifactTypeUpdateRequest(default_status="x" * 65)


def test_artifact_review_metadata_rejects_malformed_action_names() -> None:
    with pytest.raises(HTTPException) as exc:
        artifact_types_endpoint._validate_review_metadata(
            artifact_name="custom_artifact",
            actions={"bad-action": None},
            requires_review=False,
            review_resolves_on=[],
        )

    assert exc.value.status_code == 400
    assert "actions entries must match" in exc.value.detail
