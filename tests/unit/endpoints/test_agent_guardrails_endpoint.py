"""Tests for the per-agent guardrail assignment endpoints.

Exercise the ``agent_guardrails`` junction routes: the available-vs-selected
read, admin-gated attach/detach, catalog-availability gating, and loud 404s for
unknown agents/guardrails. Layout parallels ``test_agent_skills_endpoint``.
"""

from __future__ import annotations

from types import SimpleNamespace

from fastapi import HTTPException
import pytest

from app.endpoints import agent_guardrails as guardrails_endpoint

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
        "cadence": cadence,
        "enabled": enabled,
        "available_in_catalog": available_in_catalog,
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

    async def list_assigned_agent_guardrail_slugs(self, agent_id: str) -> list[str]:  # noqa: ARG002
        return [row["slug"] for row in self._assigned]

    async def assign_guardrail(self, agent_id: str, guardrail_id: str) -> bool:
        self.assigned_calls.append((agent_id, guardrail_id))
        return True

    async def unassign_guardrail(self, agent_id: str, guardrail_id: str) -> bool:
        self.unassigned_calls.append((agent_id, guardrail_id))
        return self._unassign_result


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
    async def _get_agent_by_id(_id: str):
        return SimpleNamespace(_db_agent_id="agent-db-id")

    async def _get_database():
        return db

    async def _require_admin(_current_user, *, detail: str = "") -> None:
        if admin_error is not None:
            raise admin_error

    async def _get_guardrail_settings():
        return list(_CATALOG)

    monkeypatch.setattr(guardrails_endpoint, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(guardrails_endpoint, "get_database", _get_database)
    monkeypatch.setattr(guardrails_endpoint, "require_tenant_admin_principal", _require_admin)
    monkeypatch.setattr(guardrails_endpoint, "get_guardrail_settings", _get_guardrail_settings)


@pytest.mark.asyncio
async def test_get_agent_guardrails_marks_assigned(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB(assigned=[{"slug": "pii_detection", "cadence": "every_turn"}])
    _patch(monkeypatch, db)

    response = await guardrails_endpoint.get_agent_guardrails(id="agent-1", current_user=_ADMIN_USER)

    by_id = {item.id: item for item in response}
    assert by_id["pii_detection"].assigned is True
    assert by_id["adherence_detection"].assigned is False
    assert by_id["roost_open_safety"].assigned is False
    assert by_id["pii_detection"].cadence == "every_turn"
    assert by_id["roost_open_safety"].available_in_catalog is False
    assert by_id["maximum_response_length"].stage == "response"
    assert by_id["maximum_response_length"].execution_mode == "blocking"
    assert by_id["maximum_response_length"].evaluator_type == "deterministic"
    assert by_id["email_html_compatibility"].assigned is False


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
async def test_assign_guardrail_is_idempotent(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    _patch(monkeypatch, db)

    await guardrails_endpoint.assign_guardrail_to_agent(
        id="agent-1", guardrail_id="pii_detection", current_user=_ADMIN_USER
    )
    await guardrails_endpoint.assign_guardrail_to_agent(
        id="agent-1", guardrail_id="pii_detection", current_user=_ADMIN_USER
    )

    # Upsert semantics: two assigns are accepted and converge on one binding.
    assert db.assigned_calls == [("agent-db-id", "uuid-pii"), ("agent-db-id", "uuid-pii")]


@pytest.mark.asyncio
async def test_assign_unavailable_guardrail_not_yet_assigned_409(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    _patch(monkeypatch, db)

    with pytest.raises(HTTPException) as exc:
        await guardrails_endpoint.assign_guardrail_to_agent(
            id="agent-1", guardrail_id="roost_open_safety", current_user=_ADMIN_USER
        )

    assert exc.value.status_code == 409
    assert db.assigned_calls == []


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
    db = _FakeDB()
    _patch(monkeypatch, db)

    response = await guardrails_endpoint.detach_guardrail_from_agent(
        id="agent-1", guardrail_id="pii_detection", current_user=_ADMIN_USER
    )

    assert db.unassigned_calls == [("agent-db-id", "uuid-pii")]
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
async def test_detach_unknown_guardrail_404(monkeypatch: pytest.MonkeyPatch) -> None:
    db = _FakeDB()
    _patch(monkeypatch, db)

    with pytest.raises(HTTPException) as exc:
        await guardrails_endpoint.detach_guardrail_from_agent(
            id="agent-1", guardrail_id="does_not_exist", current_user=_ADMIN_USER
        )

    assert exc.value.status_code == 404
    assert db.unassigned_calls == []
