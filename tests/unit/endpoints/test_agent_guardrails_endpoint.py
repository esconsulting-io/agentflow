"""Tests for the per-agent guardrail assignment endpoints.

Exercise the ``agent_guardrails`` junction routes: the available-vs-selected
read, admin-gated attach/detach, catalog-availability gating, and loud 404s for
unknown agents/guardrails. Layout parallels ``test_agent_skills_endpoint``.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
import pytest

from app.endpoints import agent_guardrails as guardrails_endpoint


@asynccontextmanager
async def _read_session():
    yield AsyncMock()


pytestmark = [pytest.mark.unit, pytest.mark.fast]

_ADMIN_USER = SimpleNamespace(user_id="auth0|admin", tenant_name="tenant-a")


def _catalog_setting(
    slug: str,
    *,
    cadence: str,
    stage: str = "prompt",
    execution_mode: str = "background",
    evaluator_type: str = "llm",
    available_in_catalog: bool = True,
    enabled: bool = True,
) -> dict:
    return {
        "id": slug,
        "label": slug.replace("_", " ").title(),
        "description": f"{slug} description",
        "stage": stage,
        "execution_mode": execution_mode,
        "evaluator_type": evaluator_type,
        "instance_id": None,
        "policy": "Evaluate this content." if evaluator_type == "llm" else None,
        "replacement_message": f"Blocked by {slug}.",
        "model": "openai/gpt-5.4-mini" if evaluator_type == "llm" else None,
        "config": {},
        "config_schema": {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        },
        "available_models": ["openai/gpt-5.4-mini"] if evaluator_type == "llm" else [],
        "allowed_models": ["openai/gpt-5.4-mini"] if evaluator_type == "llm" else [],
        "cadence": cadence,
        "enabled": enabled,
        "mandatory": False,
        "available_in_catalog": available_in_catalog,
        "is_custom": False,
    }


_CATALOG = [
    _catalog_setting("adherence_detection", cadence="first_message"),
    _catalog_setting("pii_detection", cadence="every_turn"),
    _catalog_setting("roost_open_safety", cadence="first_message", available_in_catalog=False),
    _catalog_setting(
        "maximum_response_length",
        cadence="every_turn",
        stage="response",
        execution_mode="blocking",
        evaluator_type="deterministic",
    ),
    _catalog_setting(
        "email_html_compatibility",
        cadence="every_turn",
        stage="response",
        execution_mode="blocking",
        evaluator_type="deterministic",
    ),
]


class _FakeDB:
    async_session_factory = staticmethod(_read_session)

    def __init__(
        self,
        *,
        rows_by_slug: dict[str, dict] | None = None,
        assigned: list[dict[str, str]] | None = None,
        unassign_result: bool = True,
    ) -> None:
        self._rows_by_slug = rows_by_slug if rows_by_slug is not None else _default_rows()
        self._assigned = assigned if assigned is not None else []
        self._unassign_result = unassign_result
        self.assigned_calls: list[tuple[str, str]] = []
        self.unassigned_calls: list[tuple[str, str]] = []

    async def get_db_guardrail(self, *, slug: str) -> dict | None:
        return self._rows_by_slug.get(slug)

    async def list_agent_guardrail_instances(self, agent_id: str, *, session=None) -> list[dict]:  # noqa: ARG002
        instances = []
        for assignment in self._assigned:
            setting = next(item for item in _CATALOG if item["id"] == assignment["slug"])
            instances.append(
                {
                    **setting,
                    "guardrail_id": _default_rows()[setting["id"]]["id"],
                    "guardrail_slug": setting["id"],
                    "instance_id": f"instance-{setting['id']}",
                    "policy": assignment.get("policy", setting["policy"]),
                    "replacement_message": assignment.get("replacement_message", setting["replacement_message"]),
                    "model": assignment.get("model", setting["model"]),
                    "config": assignment.get("config", setting["config"]),
                    "cadence": assignment.get("cadence", setting["cadence"]),
                }
            )
        return instances

    async def get_agent_guardrail_instance(self, agent_id: str, slug: str) -> dict | None:  # noqa: ARG002
        for instance in await self.list_agent_guardrail_instances(agent_id):
            if instance["guardrail_slug"] == slug:
                return instance
        return None

    async def assign_guardrail(
        self,
        agent_id: str,
        guardrail_id: str,
        *,
        assigned_by: str | None = None,
    ) -> bool:
        assert assigned_by == _ADMIN_USER.user_id
        self.assigned_calls.append((agent_id, guardrail_id))
        row = next(row for row in _default_rows().values() if row["id"] == guardrail_id)
        return row["available_in_catalog"] or any(assignment["slug"] == row["slug"] for assignment in self._assigned)

    async def unassign_guardrail(self, agent_id: str, guardrail_slug: str) -> bool:
        self.unassigned_calls.append((agent_id, guardrail_slug))
        return self._unassign_result and any(item["slug"] == guardrail_slug for item in self._assigned)


def _default_rows() -> dict[str, dict]:
    return {
        "pii_detection": {"id": "uuid-pii", "slug": "pii_detection", "available_in_catalog": True},
        "adherence_detection": {
            "id": "uuid-adherence",
            "slug": "adherence_detection",
            "available_in_catalog": True,
        },
        "roost_open_safety": {"id": "uuid-roost", "slug": "roost_open_safety", "available_in_catalog": False},
        "maximum_response_length": {
            "id": "uuid-max-length",
            "slug": "maximum_response_length",
            "available_in_catalog": True,
        },
        "email_html_compatibility": {
            "id": "uuid-email-html",
            "slug": "email_html_compatibility",
            "available_in_catalog": True,
        },
    }


def _patch(monkeypatch: pytest.MonkeyPatch, db: _FakeDB, *, admin_error: HTTPException | None = None) -> None:
    async def _get_agent_by_id(_id: str, *, session=None):
        return SimpleNamespace(_db_agent_id="agent-db-id")

    async def _get_database():
        return db

    async def _require_admin(_current_user, *, detail: str = "") -> None:
        if admin_error is not None:
            raise admin_error

    async def _get_guardrail_settings(*, session=None):
        return list(_CATALOG)

    monkeypatch.setattr(guardrails_endpoint, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(guardrails_endpoint, "get_active_agent_catalog_entry", _get_agent_by_id)
    monkeypatch.setattr(guardrails_endpoint, "get_database", _get_database)
    monkeypatch.setattr(guardrails_endpoint, "require_tenant_admin_principal", _require_admin)
    monkeypatch.setattr(guardrails_endpoint, "get_guardrail_settings", _get_guardrail_settings)


@pytest.mark.asyncio
async def test_get_agent_guardrails_marks_assigned(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB(
        assigned=[
            {
                "slug": "pii_detection",
                "cadence": "every_turn",
                "policy": "Agent-owned policy",
                "replacement_message": "Agent-owned replacement",
            }
        ]
    )
    _patch(monkeypatch, db)

    response = await guardrails_endpoint.get_agent_guardrails(id="agent-1", current_user=_ADMIN_USER)

    by_id = {item.id: item for item in response}
    assert by_id["pii_detection"].assigned is True
    assert by_id["adherence_detection"].assigned is False
    assert by_id["roost_open_safety"].assigned is False
    assert by_id["pii_detection"].cadence == "every_turn"
    assert by_id["pii_detection"].policy == "Agent-owned policy"
    assert by_id["pii_detection"].replacement_message == "Agent-owned replacement"
    assert by_id["pii_detection"].instance_id == "instance-pii_detection"
    assert by_id["pii_detection"].available_models == ["openai/gpt-5.4-mini"]
    assert by_id["pii_detection"].allowed_models == by_id["pii_detection"].available_models
    assert by_id["roost_open_safety"].available_in_catalog is False
    assert by_id["maximum_response_length"].stage == "response"
    assert by_id["maximum_response_length"].execution_mode == "blocking"
    assert by_id["maximum_response_length"].evaluator_type == "deterministic"
    assert by_id["maximum_response_length"].available_models == []
    assert by_id["email_html_compatibility"].assigned is False


@pytest.mark.asyncio
async def test_get_agent_guardrails_keeps_assigned_instance_when_catalog_row_is_hidden(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeDB(assigned=[{"slug": "pii_detection", "policy": "Agent-owned policy"}])
    _patch(monkeypatch, db)

    async def _hidden_catalog(*, session=None):
        return [setting for setting in _CATALOG if setting["id"] != "pii_detection"]

    monkeypatch.setattr(guardrails_endpoint, "get_guardrail_settings", _hidden_catalog)

    response = await guardrails_endpoint.get_agent_guardrails(id="agent-1", current_user=_ADMIN_USER)

    instance = next(item for item in response if item.id == "pii_detection")
    assert instance.assigned is True
    assert instance.available_in_catalog is False
    assert instance.policy == "Agent-owned policy"
    assert instance.available_models == ["openai/gpt-5.4-mini"]


@pytest.mark.asyncio
async def test_get_agent_guardrails_reads_model_options_from_an_llm_setting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = _FakeDB()
    _patch(monkeypatch, db)

    async def _deterministic_first_catalog(*, session=None) -> list[dict]:
        return [_CATALOG[3], *_CATALOG[:3], *_CATALOG[4:]]

    monkeypatch.setattr(guardrails_endpoint, "get_guardrail_settings", _deterministic_first_catalog)

    response = await guardrails_endpoint.get_agent_guardrails(id="agent-1", current_user=_ADMIN_USER)

    assert next(item for item in response if item.id == "pii_detection").available_models == ["openai/gpt-5.4-mini"]


@pytest.mark.asyncio
async def test_assign_guardrail_writes_junction_with_catalog_uuid(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    _patch(monkeypatch, db)

    response = await guardrails_endpoint.assign_guardrail_to_agent(
        id="agent-1", guardrail_id="pii_detection", current_user=_ADMIN_USER
    )

    assert db.assigned_calls == [("agent-db-id", "uuid-pii")]
    assert response.message == "Guardrail 'pii_detection' assigned to agent 'agent-1'"


@pytest.mark.asyncio
async def test_assign_unavailable_guardrail_not_yet_assigned_409(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    _patch(monkeypatch, db)

    with pytest.raises(HTTPException) as exc:
        await guardrails_endpoint.assign_guardrail_to_agent(
            id="agent-1", guardrail_id="roost_open_safety", current_user=_ADMIN_USER
        )

    assert exc.value.status_code == 409


@pytest.mark.asyncio
async def test_reassign_unavailable_guardrail_already_active_is_idempotent_200(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # roost is unavailable_in_catalog, but the agent already has an active
    # binding — re-applying the assignment must succeed (idempotent upsert), not 409.
    db = _FakeDB(assigned=[{"slug": "roost_open_safety", "cadence": "first_message"}])
    _patch(monkeypatch, db)

    response = await guardrails_endpoint.assign_guardrail_to_agent(
        id="agent-1", guardrail_id="roost_open_safety", current_user=_ADMIN_USER
    )

    assert db.assigned_calls == [("agent-db-id", "uuid-roost")]
    assert response.message == "Guardrail 'roost_open_safety' assigned to agent 'agent-1'"


@pytest.mark.asyncio
async def test_assign_unknown_guardrail_404(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    _patch(monkeypatch, db)

    with pytest.raises(HTTPException) as exc:
        await guardrails_endpoint.assign_guardrail_to_agent(
            id="agent-1", guardrail_id="does_not_exist", current_user=_ADMIN_USER
        )

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_assign_rejects_non_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    _patch(monkeypatch, db, admin_error=HTTPException(status_code=403, detail="nope"))

    with pytest.raises(HTTPException) as exc:
        await guardrails_endpoint.assign_guardrail_to_agent(
            id="agent-1", guardrail_id="pii_detection", current_user=_ADMIN_USER
        )

    assert exc.value.status_code == 403
    assert db.assigned_calls == []


@pytest.mark.asyncio
async def test_detach_guardrail_removes_binding(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB(assigned=[{"slug": "pii_detection"}])
    _patch(monkeypatch, db)

    response = await guardrails_endpoint.detach_guardrail_from_agent(
        id="agent-1", guardrail_id="pii_detection", current_user=_ADMIN_USER
    )

    assert db.unassigned_calls == [("agent-db-id", "pii_detection")]
    assert response.message == "Guardrail 'pii_detection' detached from agent 'agent-1'"


@pytest.mark.asyncio
async def test_detach_guardrail_uses_instance_when_catalog_row_is_hidden(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB(assigned=[{"slug": "pii_detection"}])
    db._rows_by_slug.pop("pii_detection")
    _patch(monkeypatch, db)

    response = await guardrails_endpoint.detach_guardrail_from_agent(
        id="agent-1", guardrail_id="pii_detection", current_user=_ADMIN_USER
    )

    assert db.unassigned_calls == [("agent-db-id", "pii_detection")]
    assert response.message == "Guardrail 'pii_detection' detached from agent 'agent-1'"


@pytest.mark.asyncio
async def test_detach_guardrail_404_when_not_assigned(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB(unassign_result=False)
    _patch(monkeypatch, db)

    with pytest.raises(HTTPException) as exc:
        await guardrails_endpoint.detach_guardrail_from_agent(
            id="agent-1", guardrail_id="pii_detection", current_user=_ADMIN_USER
        )

    assert exc.value.status_code == 404
    assert "not assigned" in exc.value.detail


@pytest.mark.asyncio
async def test_update_agent_guardrail_edits_the_instance(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    _patch(monkeypatch, db)

    async def _set_instance(agent_id: str, guardrail_id: str, **kwargs: object) -> dict:
        assert agent_id == "agent-db-id"
        assert guardrail_id == "pii_detection"
        assert kwargs["policy"] == "Agent policy"
        return {
            **_CATALOG[1],
            "instance_id": "instance-pii_detection",
            "policy": "Agent policy",
            "assigned": True,
        }

    monkeypatch.setattr(guardrails_endpoint, "set_agent_guardrail_setting", _set_instance)

    response = await guardrails_endpoint.update_agent_guardrail(
        guardrails_endpoint.AgentGuardrailUpdateRequest(
            policy="Agent policy",
            replacement_message="Agent replacement",
            model="openai/gpt-5.4-mini",
            config={},
            cadence="every_turn",
        ),
        id="agent-1",
        guardrail_id="pii_detection",
        current_user=_ADMIN_USER,
    )

    assert response.instance_id == "instance-pii_detection"
    assert response.policy == "Agent policy"
    assert response.assigned is True


@pytest.mark.asyncio
async def test_update_agent_guardrail_404_when_guardrail_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    _patch(monkeypatch, db)

    async def _set_instance(*_args: object, **_kwargs: object) -> dict:
        raise LookupError("Guardrail 'does_not_exist' not found")

    monkeypatch.setattr(guardrails_endpoint, "set_agent_guardrail_setting", _set_instance)

    with pytest.raises(HTTPException) as exc:
        await guardrails_endpoint.update_agent_guardrail(
            guardrails_endpoint.AgentGuardrailUpdateRequest(
                policy="Agent policy",
                replacement_message="Agent replacement",
                model="openai/gpt-5.4-mini",
                config={},
                cadence="every_turn",
            ),
            id="agent-1",
            guardrail_id="does_not_exist",
            current_user=_ADMIN_USER,
        )

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_update_agent_guardrail_404_when_instance_is_not_assigned(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    _patch(monkeypatch, db)

    async def _set_instance(*_args: object, **_kwargs: object) -> dict:
        raise LookupError("Guardrail 'pii_detection' is not assigned to agent 'agent-db-id'")

    monkeypatch.setattr(guardrails_endpoint, "set_agent_guardrail_setting", _set_instance)

    with pytest.raises(HTTPException) as exc:
        await guardrails_endpoint.update_agent_guardrail(
            guardrails_endpoint.AgentGuardrailUpdateRequest(
                policy="Agent policy",
                replacement_message="Agent replacement",
                model="openai/gpt-5.4-mini",
                config={},
                cadence="every_turn",
            ),
            id="agent-1",
            guardrail_id="pii_detection",
            current_user=_ADMIN_USER,
        )

    assert exc.value.status_code == 404


@pytest.mark.asyncio
async def test_update_agent_guardrail_maps_validation_failure_to_400(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    _patch(monkeypatch, db)

    async def _set_instance(*_args: object, **_kwargs: object) -> dict:
        raise ValueError("replacement_message is required")

    monkeypatch.setattr(guardrails_endpoint, "set_agent_guardrail_setting", _set_instance)

    with pytest.raises(HTTPException) as exc:
        await guardrails_endpoint.update_agent_guardrail(
            guardrails_endpoint.AgentGuardrailUpdateRequest(
                policy="Agent policy",
                replacement_message="Agent replacement",
                model="openai/gpt-5.4-mini",
                config={},
                cadence="every_turn",
            ),
            id="agent-1",
            guardrail_id="pii_detection",
            current_user=_ADMIN_USER,
        )

    assert exc.value.status_code == 400


@pytest.mark.asyncio
async def test_update_agent_guardrail_requires_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    _patch(monkeypatch, db, admin_error=HTTPException(status_code=403, detail="nope"))

    with pytest.raises(HTTPException) as exc:
        await guardrails_endpoint.update_agent_guardrail(
            guardrails_endpoint.AgentGuardrailUpdateRequest(
                policy="Agent policy",
                replacement_message="Agent replacement",
                model="openai/gpt-5.4-mini",
                config={},
                cadence="every_turn",
            ),
            id="agent-1",
            guardrail_id="pii_detection",
            current_user=_ADMIN_USER,
        )

    assert exc.value.status_code == 403
