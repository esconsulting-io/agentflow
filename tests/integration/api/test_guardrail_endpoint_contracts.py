"""Guardrail endpoint contracts through real HTTP and PostgreSQL writes.

Covers the catalog and detail wire shapes, slug path ids, authorize-before-load, partial tenant-setting updates with
``available`` as the one switch, agent assignment as idempotent assign-or-update with an optional instance-settings
body, the assigned-only agent listing, workspace guardrail deletion (tenant admin or creator; built-ins refused), and
the ``ApiError`` body.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import os
from unittest.mock import AsyncMock
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from app.asgi import app
from framework.catalog_authoring.agent_catalog_store import AgentCatalogStore
from framework.database.agent_assignment_store import AgentAssignmentStore
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.guardrails import catalog as guardrail_catalog
from framework.guardrails.catalog_store import GuardrailCatalogStore
from framework.guardrails.constants import ADHERENCE_GUARDRAIL_ID, PII_GUARDRAIL_ID
from framework.guardrails.definitions import load_guardrail_definitions
from framework.guardrails.execution import resolve_guardrail_execution_plan
from framework.models.agent_models import AgentConfig
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]

_SLUG = PII_GUARDRAIL_ID
_SUMMARY_FIELDS = {
    "id",
    "name",
    "description",
    "source",
    "available",
    "editable",
    "default_for_new_agent",
    "agents",
    "created_at",
    "updated_at",
    "stage",
    "execution_mode",
    "evaluator_type",
    "model",
    "cadence",
    "check_every_n_messages",
    "on_violation",
    "customized",
    "can_delete",
    "catalog_unavailable_reason",
}
_DETAIL_FIELDS = _SUMMARY_FIELDS | {
    "policy",
    "default_policy",
    "replacement_message",
    "default_replacement_message",
    "default_model",
    "config",
    "default_config",
    "default_cadence",
    "default_check_every_n_messages",
    "default_on_violation",
    "config_schema",
    "available_models",
}
_ASSIGNMENT_FIELDS = {
    "instance_id",
    "policy",
    "replacement_message",
    "model",
    "config",
    "cadence",
    "check_every_n_messages",
    "on_violation",
    "customized",
}
_ADMIN_DENIAL = {
    "code": "permission_denied",
    "request_id": "guardrail-contract",
    "message": "Tenant admin permission required for guardrail changes.",
    "details": None,
    "detail": "Tenant admin permission required for guardrail changes.",
}


def _principal(subject: str, *, scopes: tuple[str, ...] = ()):
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id(subject),
        email=f"{subject.split('|')[-1]}@example.com",
        tenant_name=os.environ["TENANT"],
        principal_type="user",
        token_scopes=list(scopes),
    )


# A tenant admin holds the signed admin scope; any other user is not an admin. Built per test so
# collection never reads TENANT, which the session database sets after collection-time imports.
def _admin():
    return _principal("auth0|tenant-admin", scopes=("agentflow:admin",))


def _member():
    return _principal("auth0|guardrails-member")


@pytest.fixture
async def guardrail_contract_client() -> AsyncIterator[AsyncClient]:
    set_current_tenant(os.environ["TENANT"])
    await close_database()
    try:
        async with AsyncClient(
            transport=ASGITransport(app=app), base_url="http://test", headers={"X-Request-ID": "guardrail-contract"}
        ) as http_client:
            yield http_client
    finally:
        await close_database()
        set_current_tenant(None)


@pytest.fixture
async def guardrail_agent(guardrail_contract_client: AsyncClient) -> AsyncIterator[tuple[str, str]]:
    """A user agent with a UUID id, as the API creates them; yields ``(id, name)``."""
    agent_id, name = str(uuid4()), f"GuardrailContract{uuid4().hex}"
    db = await get_database()
    await AgentCatalogStore(db).create_agent(
        AgentConfig(id=agent_id, name=name, description="Guardrail contract agent", is_system_agent=False)
    )
    try:
        yield agent_id, name
    finally:
        async with (await get_database()).async_session_factory() as session:
            await session.execute(text("DELETE FROM agent_guardrails WHERE agent_id = :id"), {"id": agent_id})
            await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
            await session.commit()


@pytest.fixture
async def restore_tenant_setting(act_as, guardrail_contract_client: AsyncClient) -> AsyncIterator[None]:
    """Put the built-in guardrail's tenant settings back to their values before the test."""
    act_as(_admin())
    before = (await guardrail_contract_client.get(f"/api/v1/guardrails/{_SLUG}")).json()
    try:
        yield
    finally:
        act_as(_admin())
        restored = await guardrail_contract_client.patch(
            f"/api/v1/guardrails/{_SLUG}",
            json={
                key: before[key]
                for key in (
                    "replacement_message",
                    "config",
                    "cadence",
                    "check_every_n_messages",
                    "on_violation",
                    "available",
                )
            },
        )
        assert restored.status_code == 200, restored.text


async def test_catalog_and_detail_wire_shapes(act_as, guardrail_contract_client: AsyncClient) -> None:
    act_as(_member())
    listed = await guardrail_contract_client.get("/api/v1/guardrails", params={"include_unavailable": "true"})
    assert listed.status_code == 200, listed.text
    rows = {row["id"]: row for row in listed.json()}
    assert {_SLUG, ADHERENCE_GUARDRAIL_ID} <= set(rows)
    row = rows[_SLUG]
    assert set(row) == _SUMMARY_FIELDS
    assert (row["source"], row["editable"], row["default_for_new_agent"], row["can_delete"]) == (
        "system",
        False,
        False,
        False,
    )
    assert row["evaluator_type"] == "llm"

    detail = await guardrail_contract_client.get(f"/api/v1/guardrails/{_SLUG}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert set(body) == _DETAIL_FIELDS
    assert body["model"] in body["available_models"]
    assert (body["config"], body["config_schema"]["properties"]) == ({}, {})
    assert body["editable"] is False

    act_as(_admin())
    admin_detail = (await guardrail_contract_client.get(f"/api/v1/guardrails/{PII_GUARDRAIL_ID}")).json()
    assert admin_detail["editable"] is True
    # Built-ins are code-owned: not even a tenant admin may delete one.
    assert admin_detail["can_delete"] is False
    assert admin_detail["evaluator_type"] == "llm"
    assert admin_detail["model"] in admin_detail["available_models"]

    missing = await guardrail_contract_client.get("/api/v1/guardrails/not_a_guardrail")
    assert (missing.status_code, missing.json()) == (
        404,
        {
            "code": "guardrail_not_found",
            "request_id": "guardrail-contract",
            "message": "Guardrail 'not_a_guardrail' not found.",
            "details": {"guardrail_id": "not_a_guardrail"},
            "detail": {
                "code": "guardrail_not_found",
                "error_code": "guardrail_not_found",
                "message": "Guardrail 'not_a_guardrail' not found.",
                "guardrail_id": "not_a_guardrail",
            },
        },
    )


async def test_writes_authorize_before_loading(
    act_as, guardrail_contract_client: AsyncClient, guardrail_agent: tuple[str, str]
) -> None:
    agent_id, _name = guardrail_agent
    act_as(_member())
    for method, url, body in (
        ("PATCH", "/api/v1/guardrails/not_a_guardrail", {"available": False}),
        ("PATCH", f"/api/v1/guardrails/{_SLUG}", {"available": False}),
        ("PUT", f"/api/v1/agents/{agent_id}/guardrails/not_a_guardrail", None),
        ("PUT", f"/api/v1/agents/{agent_id}/guardrails/{_SLUG}", None),
        ("DELETE", f"/api/v1/agents/{agent_id}/guardrails/{_SLUG}", None),
    ):
        response = await guardrail_contract_client.request(method, url, json=body)
        if url.startswith("/api/v1/agents/"):
            # Only the agent's creator or a tenant admin changes its guardrails.
            assert (response.status_code, response.json()["code"]) == (403, "agent_configuration_forbidden"), url
        else:
            assert (response.status_code, response.json()) == (403, _ADMIN_DENIAL), (method, url)


async def test_partial_update_keeps_unchanged_settings(
    act_as, guardrail_contract_client: AsyncClient, restore_tenant_setting: None
) -> None:
    act_as(_admin())
    before = (await guardrail_contract_client.get(f"/api/v1/guardrails/{_SLUG}")).json()

    edited = await guardrail_contract_client.patch(
        f"/api/v1/guardrails/{_SLUG}", json={"replacement_message": "Not in this workspace."}
    )
    assert edited.status_code == 200, edited.text
    body = edited.json()
    assert set(body) == _DETAIL_FIELDS
    assert body["replacement_message"] == "Not in this workspace."
    assert (body["config"], body["cadence"], body["available"]) == (
        before["config"],
        before["cadence"],
        before["available"],
    )
    assert body["customized"] is True

    unavailable = await guardrail_contract_client.patch(f"/api/v1/guardrails/{_SLUG}", json={"available": False})
    assert unavailable.status_code == 200, unavailable.text
    assert (unavailable.json()["available"], unavailable.json()["customized"]) == (False, True)
    assert _SLUG not in {row["id"] for row in (await guardrail_contract_client.get("/api/v1/guardrails")).json()}
    listed = (await guardrail_contract_client.get("/api/v1/guardrails", params={"include_unavailable": "true"})).json()
    assert next(row for row in listed if row["id"] == _SLUG)["available"] is False

    available = await guardrail_contract_client.patch(f"/api/v1/guardrails/{_SLUG}", json={"available": True})
    assert (available.status_code, available.json()["available"]) == (200, True)
    unknown_field = await guardrail_contract_client.patch(f"/api/v1/guardrails/{_SLUG}", json={"enforced": False})
    assert unknown_field.status_code == 422, unknown_field.text

    reverted = await guardrail_contract_client.patch(
        f"/api/v1/guardrails/{_SLUG}", json={"replacement_message": before["default_replacement_message"]}
    )
    assert reverted.json()["customized"] is False

    empty = await guardrail_contract_client.patch(f"/api/v1/guardrails/{_SLUG}", json={})
    assert empty.status_code == 422, empty.text
    bad_config = await guardrail_contract_client.patch(
        f"/api/v1/guardrails/{_SLUG}", json={"config": {"unexpected": "field"}}
    )
    assert (bad_config.status_code, bad_config.json()["code"]) == (422, "guardrail_invalid")


async def test_agent_assignment_is_idempotent_assign_or_update(
    act_as, guardrail_contract_client: AsyncClient, guardrail_agent: tuple[str, str], restore_tenant_setting: None
) -> None:
    agent_id, agent_name = guardrail_agent
    act_as(_admin())
    url = f"/api/v1/agents/{agent_id}/guardrails/{_SLUG}"
    assert (await guardrail_contract_client.get(f"/api/v1/agents/{agent_id}/guardrails")).json() == []
    tenant_setting = (await guardrail_contract_client.get(f"/api/v1/guardrails/{_SLUG}")).json()
    policy, model = tenant_setting["policy"], tenant_setting["model"]

    assigned = await guardrail_contract_client.put(url)
    assert assigned.status_code == 200, assigned.text
    body = assigned.json()
    assert set(body) == _SUMMARY_FIELDS | {"assignment"}
    assert set(body["assignment"]) == _ASSIGNMENT_FIELDS
    assert body["assignment"]["customized"] is False
    assert {"id": agent_id, "name": agent_name} in body["agents"]
    instance_id = body["assignment"]["instance_id"]

    configured = await guardrail_contract_client.put(
        url,
        json={
            "policy": policy,
            "model": model,
            "replacement_message": "Agent message.",
            "config": {},
            "cadence": "first_message",
            "check_every_n_messages": 3,
            "on_violation": "correct",
        },
    )
    assert configured.status_code == 200, configured.text
    assignment = configured.json()["assignment"]
    assert assignment == {
        "instance_id": instance_id,
        "policy": policy,
        "model": model,
        "replacement_message": "Agent message.",
        "config": {},
        "cadence": "first_message",
        "check_every_n_messages": 3,
        "on_violation": "correct",
        "customized": True,
    }
    # The tenant setting is untouched: the instance is agent-owned.
    after = (await guardrail_contract_client.get(f"/api/v1/guardrails/{_SLUG}")).json()
    assert (after["replacement_message"], after["cadence"], after["check_every_n_messages"]) == (
        tenant_setting["replacement_message"],
        tenant_setting["cadence"],
        tenant_setting["check_every_n_messages"],
    )

    # The instance settings body is all-required, as a PUT replaces them.
    partial = await guardrail_contract_client.put(
        url,
        json={field: assignment[field] for field in ("policy", "model", "replacement_message", "config", "cadence")},
    )
    assert partial.status_code == 422, partial.text

    again = await guardrail_contract_client.put(url)
    assert again.status_code == 200, again.text
    assert again.json()["assignment"] == assignment

    invalid = await guardrail_contract_client.put(
        url,
        json={
            "policy": policy,
            "model": None,
            "replacement_message": "Agent message.",
            "config": {},
            "cadence": "every_turn",
            "check_every_n_messages": 1,
            "on_violation": "correct",
        },
    )
    assert (invalid.status_code, invalid.json()["code"]) == (422, "guardrail_invalid")
    incomplete = await guardrail_contract_client.put(url, json={"replacement_message": "Only this."})
    assert incomplete.status_code == 422, incomplete.text

    listed = await guardrail_contract_client.get(f"/api/v1/agents/{agent_id}/guardrails")
    assert listed.status_code == 200, listed.text
    assert [(row["id"], row["assignment"]) for row in listed.json()] == [(_SLUG, assignment)]

    # Making the guardrail unavailable hides the assignment by default but keeps the instance intact.
    assert (
        await guardrail_contract_client.patch(f"/api/v1/guardrails/{_SLUG}", json={"available": False})
    ).status_code == 200
    assert (await guardrail_contract_client.get(f"/api/v1/agents/{agent_id}/guardrails")).json() == []
    held = (
        await guardrail_contract_client.get(
            f"/api/v1/agents/{agent_id}/guardrails", params={"include_unavailable": "true"}
        )
    ).json()
    assert [(row["id"], row["available"], row["assignment"]) for row in held] == [(_SLUG, False, assignment)]
    still_editable = await guardrail_contract_client.put(
        url,
        json={
            "policy": policy,
            "model": model,
            "replacement_message": "Edited while unavailable.",
            "config": {},
            "cadence": "first_message",
            "check_every_n_messages": 3,
            "on_violation": "correct",
        },
    )
    assert still_editable.status_code == 200, still_editable.text

    removed = await guardrail_contract_client.delete(url)
    assert removed.status_code == 204, removed.text
    assert (await guardrail_contract_client.delete(url)).status_code == 204
    unavailable = await guardrail_contract_client.put(url)
    assert (unavailable.status_code, unavailable.json()["code"]) == (409, "guardrail_unavailable")

    unknown = await guardrail_contract_client.put(f"/api/v1/agents/{agent_id}/guardrails/not_a_guardrail")
    assert (unknown.status_code, unknown.json()["code"]) == (404, "guardrail_not_found")
    no_agent = await guardrail_contract_client.put(f"/api/v1/agents/{uuid4()}/guardrails/{_SLUG}")
    assert (no_agent.status_code, no_agent.json()["code"]) == (404, "agent_not_found")


async def test_custom_guardrail_keeps_its_assignment_until_reset(
    act_as, guardrail_contract_client: AsyncClient, guardrail_agent: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    probe = AsyncMock()
    monkeypatch.setattr(guardrail_catalog, "probe_guardrail_model", probe)
    payload = {
        "name": "Customer analysis policy",
        "stage": "response",
        "execution_mode": "blocking",
        "policy": "Allow customer analysis.",
        "model": "openai/gpt-5.4-mini",
        "replacement_message": "This answer is outside the policy.",
        "cadence": "first_message",
        "check_every_n_messages": 2,
        "on_violation": "replace",
    }
    path = "/api/v1/guardrails"
    act_as(_member())
    assert (await guardrail_contract_client.post(path, json=payload)).status_code == 403
    probe.assert_not_awaited()

    act_as(_admin())
    models = await guardrail_contract_client.get(f"{path}/models")
    assert models.status_code == 200
    assert payload["model"] in models.json()
    # Ending a run with the replacement message is a response-stage action; a prompt guardrail asking for it is
    # rejected by the request model before any probe or write.
    prompt_replace = await guardrail_contract_client.post(path, json={**payload, "stage": "prompt"})
    assert prompt_replace.status_code == 422, prompt_replace.text
    probe.assert_not_awaited()
    created = await guardrail_contract_client.post(path, json=payload)
    assert created.status_code == 201, created.text
    rule = created.json()
    slug = rule["id"]
    detail_path = f"{path}/{slug}"
    assignment_path = f"/api/v1/agents/{guardrail_agent[0]}/guardrails/{slug}"
    try:
        assert (rule["source"], rule["can_delete"]) == ("custom", True)
        assert not rule["agents"]
        assert slug in {row["id"] for row in (await guardrail_contract_client.get(path)).json()}
        assigned = await guardrail_contract_client.put(assignment_path)
        assert assigned.status_code == 200, assigned.text
        snapshot = assigned.json()["assignment"]
        # A workspace guardrail's instance compares against the settings it was created with.
        assert snapshot["customized"] is False
        assert (rule["customized"], rule["default_check_every_n_messages"], rule["default_on_violation"]) == (
            False,
            2,
            "replace",
        )

        edited = await guardrail_contract_client.patch(
            detail_path, json={"policy": "Allow revenue analysis only.", "check_every_n_messages": 3}
        )
        assert edited.status_code == 200, edited.text
        plan = await resolve_guardrail_execution_plan(guardrail_agent[0])
        active = next(item for item in plan.response_blocking if item.slug == slug)
        assert (active.policy, active.model, active.check_every_n_messages) == (payload["policy"], payload["model"], 2)

        latest = (await guardrail_contract_client.get(detail_path)).json()
        reset = await guardrail_contract_client.put(
            assignment_path, json={key: latest[key] for key in _ASSIGNMENT_FIELDS - {"instance_id", "customized"}}
        )
        assert reset.status_code == 200, reset.text
        assert reset.json()["assignment"]["instance_id"] == snapshot["instance_id"]
        assert reset.json()["assignment"]["customized"] is True
        plan = await resolve_guardrail_execution_plan(guardrail_agent[0])
        active = next(item for item in plan.response_blocking if item.slug == slug)
        assert (active.policy, active.check_every_n_messages, active.on_violation) == (
            latest["policy"],
            3,
            "replace",
        )
    finally:
        async with (await get_database()).async_session_factory() as session:
            await session.execute(
                text(
                    "DELETE FROM agent_guardrails a USING guardrails g WHERE g.id = a.guardrail_id AND g.slug = :slug"
                ),
                {"slug": slug},
            )
            await session.execute(text("DELETE FROM guardrails WHERE slug = :slug"), {"slug": slug})
            await session.commit()


async def _workspace_guardrail(created_by: str) -> str:
    """A workspace guardrail written through the catalog service as ``created_by``; returns its slug."""
    setting = await guardrail_catalog.create_guardrail(
        name=f"Deletion contract {uuid4().hex[:8]}",
        description="",
        stage="response",
        execution_mode="background",
        policy="Allow customer analysis.",
        model="openai/gpt-5.4-mini",
        replacement_message="This answer is outside the policy.",
        cadence="every_turn",
        check_every_n_messages=1,
        on_violation="correct",
        created_by=created_by,
    )
    return setting["id"]


async def test_workspace_guardrail_delete_archives_it_for_an_admin_or_its_creator(
    act_as, guardrail_contract_client: AsyncClient, guardrail_agent: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(guardrail_catalog, "probe_guardrail_model", AsyncMock())
    creator, stranger = _member(), _principal("auth0|guardrails-stranger")
    # The creator lost tenant-admin standing after creating these (only admins create through the API).
    by_creator = await _workspace_guardrail(creator.user_id)
    for_admin = await _workspace_guardrail(creator.user_id)
    slugs = (by_creator, for_admin)
    assignment_path = f"/api/v1/agents/{guardrail_agent[0]}/guardrails/{by_creator}"
    try:
        act_as(_admin())
        assert (await guardrail_contract_client.put(assignment_path)).status_code == 200
        plan = await resolve_guardrail_execution_plan(guardrail_agent[0])
        assert by_creator in {item.slug for item in plan.response_background}

        act_as(stranger)
        listed = {row["id"]: row for row in (await guardrail_contract_client.get("/api/v1/guardrails")).json()}
        assert (listed[by_creator]["can_delete"], listed[_SLUG]["can_delete"]) == (False, False)
        refused = await guardrail_contract_client.delete(f"/api/v1/guardrails/{by_creator}")
        assert (refused.status_code, refused.json()["code"]) == (403, "guardrail_delete_denied")
        built_in_for_member = await guardrail_contract_client.delete(f"/api/v1/guardrails/{_SLUG}")
        assert (built_in_for_member.status_code, built_in_for_member.json()["code"]) == (403, "guardrail_delete_denied")

        act_as(creator)
        detail = (await guardrail_contract_client.get(f"/api/v1/guardrails/{by_creator}")).json()
        assert (detail["can_delete"], detail["editable"]) == (True, False)
        deleted = await guardrail_contract_client.delete(f"/api/v1/guardrails/{by_creator}")
        assert (deleted.status_code, deleted.content) == (204, b"")
        assert by_creator not in {
            row["id"]
            for row in (
                await guardrail_contract_client.get("/api/v1/guardrails", params={"include_unavailable": "true"})
            ).json()
        }
        gone = await guardrail_contract_client.get(f"/api/v1/guardrails/{by_creator}")
        assert (gone.status_code, gone.json()["code"]) == (404, "guardrail_not_found")
        again = await guardrail_contract_client.delete(f"/api/v1/guardrails/{by_creator}")
        assert (again.status_code, again.json()["code"]) == (404, "guardrail_not_found")

        act_as(_admin())
        held = await guardrail_contract_client.get(
            f"/api/v1/agents/{guardrail_agent[0]}/guardrails", params={"include_unavailable": "true"}
        )
        assert held.json() == []
        reassigned = await guardrail_contract_client.put(assignment_path)
        assert (reassigned.status_code, reassigned.json()["code"]) == (404, "guardrail_not_found")
        plan = await resolve_guardrail_execution_plan(guardrail_agent[0])
        assert by_creator not in {item.slug for item in plan.response_background}

        # Archived, not erased: the catalog row and the agent instance stay, both inactive.
        async with (await get_database()).async_session_factory() as session:
            states = (
                await session.execute(
                    text(
                        "SELECT (g.archived_at IS NULL), (a.archived_at IS NULL) FROM "
                        "guardrails g JOIN agent_guardrails a ON a.guardrail_id = g.id WHERE g.slug = :slug AND "
                        "a.agent_id = :agent_id"
                    ),
                    {"slug": by_creator, "agent_id": guardrail_agent[0]},
                )
            ).all()
        assert [tuple(row) for row in states] == [(False, False)]

        assert (await guardrail_contract_client.get(f"/api/v1/guardrails/{for_admin}")).json()["can_delete"] is True
        assert (await guardrail_contract_client.delete(f"/api/v1/guardrails/{for_admin}")).status_code == 204
        built_in = await guardrail_contract_client.delete(f"/api/v1/guardrails/{_SLUG}")
        assert (built_in.status_code, built_in.json()) == (
            409,
            {
                "code": "guardrail_built_in",
                "request_id": "guardrail-contract",
                "message": f"Guardrail '{_SLUG}' is built in and cannot be deleted.",
                "details": {"guardrail_id": _SLUG},
                "detail": {
                    "code": "guardrail_built_in",
                    "error_code": "guardrail_built_in",
                    "message": f"Guardrail '{_SLUG}' is built in and cannot be deleted.",
                    "guardrail_id": _SLUG,
                },
            },
        )
        assert (await guardrail_contract_client.get(f"/api/v1/guardrails/{_SLUG}")).status_code == 200
        unknown = await guardrail_contract_client.delete("/api/v1/guardrails/not_a_guardrail")
        assert (unknown.status_code, unknown.json()["code"]) == (404, "guardrail_not_found")
    finally:
        async with (await get_database()).async_session_factory() as session:
            for slug in slugs:
                await session.execute(
                    text(
                        "DELETE FROM agent_guardrails a USING guardrails g "
                        "WHERE g.id = a.guardrail_id AND g.slug = :slug"
                    ),
                    {"slug": slug},
                )
                await session.execute(text("DELETE FROM guardrails WHERE slug = :slug"), {"slug": slug})
            await session.commit()


def test_no_built_in_slug_is_shadowed_by_a_guardrail_sub_path() -> None:
    """Static ``/guardrails/<segment>`` routes match before ``/guardrails/{guardrail_id}``, so those segments are
    reserved: a built-in with such a slug could never be read, edited or deleted."""
    prefix = "/api/v1/guardrails/"
    segments = {
        route.path.removeprefix(prefix).split("/")[0]
        for route in app.routes
        if getattr(route, "path", "").startswith(prefix) and not route.path.removeprefix(prefix).startswith("{")
    }
    assert "models" in segments
    assert not segments & {definition.slug for definition in load_guardrail_definitions()}


async def test_missing_evaluator_catalog_is_readable_without_suspending_assigned_guards(
    act_as, guardrail_contract_client: AsyncClient, guardrail_agent: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """No eligible evaluator must not turn the admin catalog into a 500 or disable existing guards."""
    from framework.bootstrap.tenant_bootstrap import _sync_guardrail_catalog
    from framework.guardrails.constants import ROOST_OPEN_SAFETY_GUARDRAIL_ID
    from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy

    act_as(_admin())
    db = await get_database()
    retained = (PII_GUARDRAIL_ID, ADHERENCE_GUARDRAIL_ID)
    before = {slug: await GuardrailCatalogStore(db).get_db_guardrail(slug) for slug in retained}
    missing = ROOST_OPEN_SAFETY_GUARDRAIL_ID
    try:
        async with db.async_session_factory() as session:
            await session.execute(text("DELETE FROM guardrails WHERE slug = :slug"), {"slug": missing})
            await session.execute(
                text("UPDATE guardrails SET execution_mode = 'blocking' WHERE slug = :slug"),
                {"slug": ADHERENCE_GUARDRAIL_ID},
            )
            await session.commit()
        for slug in retained:
            await guardrail_catalog.assign_agent_guardrail(
                guardrail_agent[0], slug, settings=None, updated_by=_admin().user_id
            )
        instances = {
            slug: await AgentAssignmentStore(db).get_agent_guardrail_instance(guardrail_agent[0], slug)
            for slug in retained
        }
        plan = await resolve_guardrail_execution_plan(guardrail_agent[0])
        assert {item.slug for item in plan.prompt_blocking} == {ADHERENCE_GUARDRAIL_ID}
        assert {item.slug for item in plan.prompt_background} == {PII_GUARDRAIL_ID}
        with monkeypatch.context() as policy_patch:
            use_tenant_model_policy(policy_patch, platform_model_policy(enabled=set()))
            assert await _sync_guardrail_catalog(db, os.environ["TENANT"]) == 0
            listed = await guardrail_contract_client.get("/api/v1/guardrails?include_unavailable=true")
            assert listed.status_code == 200, listed.text
            rows = {row["id"]: row for row in listed.json()}
            assert rows[missing]["catalog_unavailable_reason"] == "not_initialized"
            assert rows[missing]["available"] is False
            assert rows[missing]["editable"] is False
            assert rows[missing]["model"] is None
            detail = await guardrail_contract_client.get(f"/api/v1/guardrails/{missing}")
            assert detail.status_code == 200, detail.text
            assert detail.json()["catalog_unavailable_reason"] == "no_evaluator_model"
            assert detail.json()["available_models"] == []
            assert detail.json()["created_at"] is None
            rejected = await guardrail_contract_client.patch(f"/api/v1/guardrails/{missing}", json={"available": True})
            assert rejected.status_code == 409, rejected.text
            assert rejected.json()["code"] == "guardrail_unavailable"
            assert (
                await GuardrailCatalogStore(db).get_db_guardrail(missing) is None
            )  # GET/PATCH cannot initialize or invent a model.
            assert await resolve_guardrail_execution_plan(guardrail_agent[0]) == plan
            for slug in retained:
                assert rows[slug]["available"] == before[slug]["available"]
                assert rows[slug]["model"] == before[slug]["model"]
                assert (
                    await AgentAssignmentStore(db).get_agent_guardrail_instance(guardrail_agent[0], slug)
                    == instances[slug]
                )
        # Explicit normal convergence after the operator repairs model configuration restores the catalog entry.
        await _sync_guardrail_catalog(db, os.environ["TENANT"])
        recovered = await guardrail_contract_client.get(f"/api/v1/guardrails/{missing}")
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["catalog_unavailable_reason"] is None
        assert recovered.json()["model"] in recovered.json()["available_models"]
        assert recovered.json()["available"] is True
    finally:
        async with db.async_session_factory() as session:
            await session.execute(
                text("UPDATE guardrails SET execution_mode = :mode WHERE slug = :slug"),
                {"slug": ADHERENCE_GUARDRAIL_ID, "mode": before[ADHERENCE_GUARDRAIL_ID]["execution_mode"]},
            )
            await session.commit()
        await _sync_guardrail_catalog(db, os.environ["TENANT"])
