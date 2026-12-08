"""Mention type endpoint contracts through real HTTP and PostgreSQL writes.

Covers the catalog wire shape (summary and detail), canonical path ids with ``?name=`` lookup, authorize-before-load,
``agent_ids`` on create (including rollback), system-type availability-only edits, unavailable types (hidden by
default, not searchable or assignable, still resolvable for saved conversations), agent assignment over the stored
selection, agent search, delete unassigning the type, and the ``ApiError`` body.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import os
from uuid import uuid4

from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text

from app.asgi import app
from app.middleware.auth0_middleware import get_current_user
from framework.database.connection import close_database, get_database, set_current_tenant
from framework.mentions.defaults import get_builtin_mention_definitions
from framework.models.agent_models import AgentConfig
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]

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
    "label",
    "trigger",
    "icon",
    "icon_color",
    "provider_key",
    "display_config",
    "drawer_config",
    "hover_config",
    "enrichment_config",
    "ref_config",
    "searchable",
    "source_connected",
}
_DETAIL_FIELDS = _SUMMARY_FIELDS | {"source_config"}
_ADMIN_DENIAL = {
    "code": "permission_denied",
    "message": "Tenant admin permission required for mention type changes.",
    "details": None,
    "detail": "Tenant admin permission required for mention type changes.",
}
_OPTIONS = {"options": [{"id": "ada", "name": "Ada Smith"}]}


def _principal(subject: str):
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id(subject),
        email=f"{subject.split('|')[-1]}@example.com",
        tenant_name=os.environ["TENANT"],
        principal_type="user",
        token_scopes=[],
    )


# The development bypass principal is the tenant admin; any other user is not.
def _admin():
    return _principal("dev|local-dev-user")


def _member():
    return _principal("auth0|mention-types-member")


def _act_as(principal) -> None:
    app.dependency_overrides[get_current_user] = lambda: principal


@pytest.fixture
async def client() -> AsyncIterator[AsyncClient]:
    set_current_tenant(os.environ["TENANT"])
    await close_database()
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as http_client:
            yield http_client
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        await close_database()
        set_current_tenant(None)


async def _create_agent(metadata: dict | None = None) -> tuple[str, str]:
    agent_id, name = str(uuid4()), f"MentionTypeContract{uuid4().hex}"
    await (await get_database()).create_agent(
        AgentConfig(
            id=agent_id,
            name=name,
            description="Mention type contract agent",
            is_system_agent=False,
            metadata=metadata or {},
        )
    )
    return agent_id, name


async def _delete_agent(agent_id: str) -> None:
    async with (await get_database()).async_session_factory() as session:
        await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
        await session.commit()


async def _selection(agent_id: str) -> list[str] | None:
    async with (await get_database()).async_session_factory() as session:
        metadata = (
            await session.execute(text("SELECT extra_metadata FROM agents WHERE id = :id"), {"id": agent_id})
        ).scalar_one()
    return (metadata or {}).get("mention_type_keys")


async def _purge(mention_type: dict) -> None:
    async with (await get_database()).async_session_factory() as session:
        await session.execute(text("DELETE FROM mention_types WHERE key = :key"), {"key": mention_type["name"]})
        await session.execute(
            text("DELETE FROM mention_type_availability WHERE mention_type_key = :key"), {"key": mention_type["name"]}
        )
        await session.commit()


async def _create(client: AsyncClient, **fields) -> dict:
    created = await client.post(
        "/api/v1/mention-types",
        json={
            "name": f"contract_{uuid4().hex[:12]}",
            "label": "Contract",
            "provider_key": "static",
            "source_config": _OPTIONS,
            **fields,
        },
    )
    assert created.status_code == 201, created.text
    return created.json()


async def test_custom_type_round_trips_through_the_catalog_wire_shape(client: AsyncClient) -> None:
    _act_as(_admin())
    created = await _create(client)
    try:
        assert set(created) == _DETAIL_FIELDS
        assert (created["source"], created["editable"], created["available"], created["default_for_new_agent"]) == (
            "custom",
            True,
            True,
            True,
        )
        assert created["source_config"] == _OPTIONS
        assert (created["searchable"], created["source_connected"]) == (True, True)

        listed = await client.get("/api/v1/mention-types", params={"name": created["name"]})
        assert listed.status_code == 200, listed.text
        [row] = listed.json()
        assert set(row) == _SUMMARY_FIELDS
        assert row["id"] == created["id"]

        detail = await client.get(f"/api/v1/mention-types/{created['id']}")
        assert detail.json() == created

        # A member sees the type but not its provider configuration.
        _act_as(_member())
        member_detail = (await client.get(f"/api/v1/mention-types/{created['id']}")).json()
        assert (member_detail["editable"], member_detail["source_config"]) == (False, None)

        # Ids are canonical; a name is not an id.
        by_name = await client.get(f"/api/v1/mention-types/{created['name']}")
        assert by_name.status_code == 422, by_name.text
        missing_id = str(uuid4())
        missing = await client.get(f"/api/v1/mention-types/{missing_id}")
        assert missing.status_code == 404
        assert missing.json() == {
            "request_id": missing.headers["X-Request-ID"],
            "code": "mention_type_not_found",
            "message": f"Mention type '{missing_id}' not found.",
            "details": {"mention_type_id": missing_id},
            "detail": {
                "code": "mention_type_not_found",
                "error_code": "mention_type_not_found",
                "message": f"Mention type '{missing_id}' not found.",
                "mention_type_id": missing_id,
            },
        }

        _act_as(_admin())
        taken = await client.post("/api/v1/mention-types", json={"name": created["name"], "label": "Again"})
        assert (taken.status_code, taken.json()["code"]) == (409, "mention_type_name_taken")
        invalid = await client.post(
            "/api/v1/mention-types",
            json={"name": f"invalid_{uuid4().hex[:12]}", "label": "Invalid", "provider_key": "missing_provider"},
        )
        assert (invalid.status_code, invalid.json()["code"]) == (422, "mention_type_invalid")

        updated = await client.patch(f"/api/v1/mention-types/{created['id']}", json={"label": "Renamed"})
        assert updated.status_code == 200, updated.text
        assert updated.json()["label"] == "Renamed"
    finally:
        await _purge(created)


async def test_non_admins_are_forbidden_before_types_or_agents_are_loaded(client: AsyncClient) -> None:
    system_id = get_builtin_mention_definitions()[0].id
    missing_type, missing_agent = str(uuid4()), str(uuid4())
    _act_as(_member())
    requests: list[tuple[str, str, dict | None]] = [
        (
            "POST",
            "/api/v1/mention-types",
            {"name": "member_type", "label": "Member", "provider_key": "static", "source_config": _OPTIONS},
        ),
        ("PATCH", f"/api/v1/mention-types/{system_id}", {"available": False}),
        ("PATCH", f"/api/v1/mention-types/{missing_type}", {"available": False}),
        ("DELETE", f"/api/v1/mention-types/{missing_type}", None),
        ("PUT", f"/api/v1/agents/{missing_agent}/mention-types/{system_id}", None),
        ("DELETE", f"/api/v1/agents/{missing_agent}/mention-types/{missing_type}", None),
    ]
    for method, path, body in requests:
        response = await client.request(method, path, json=body)
        assert (response.status_code, response.json()) == (
            403,
            {**_ADMIN_DENIAL, "request_id": response.headers["X-Request-ID"]},
        ), (method, path)


async def test_system_type_takes_only_availability_and_unavailable_types_gate_new_use(client: AsyncClient) -> None:
    system = get_builtin_mention_definitions()[0]
    agent_id, _name = await _create_agent()
    _act_as(_admin())
    try:
        renamed = await client.patch(f"/api/v1/mention-types/{system.id}", json={"label": "Renamed"})
        assert (renamed.status_code, renamed.json()["code"]) == (409, "mention_type_not_editable")
        deleted = await client.delete(f"/api/v1/mention-types/{system.id}")
        assert (deleted.status_code, deleted.json()["code"]) == (409, "mention_type_not_editable")

        paused = await client.patch(f"/api/v1/mention-types/{system.id}", json={"available": False})
        assert paused.status_code == 200, paused.text
        assert (paused.json()["available"], paused.json()["source"], paused.json()["source_config"]) == (
            False,
            "system",
            None,
        )
        default_list = [item["id"] for item in (await client.get("/api/v1/mention-types")).json()]
        assert system.id not in default_list
        full_list = (await client.get("/api/v1/mention-types", params={"include_unavailable": "true"})).json()
        assert system.id in [item["id"] for item in full_list]

        assigned = await client.get(f"/api/v1/agents/{agent_id}/mention-types")
        assert system.id not in [item["id"] for item in assigned.json()]
        assigned_all = await client.get(f"/api/v1/agents/{agent_id}/mention-types?include_unavailable=true")
        assert system.id in [item["id"] for item in assigned_all.json()]

        assign = await client.put(f"/api/v1/agents/{agent_id}/mention-types/{system.id}")
        assert (assign.status_code, assign.json()["code"]) == (409, "mention_type_unavailable")
        search = await client.get(f"/api/v1/mention-types/{system.id}/search", params={"q": "x"})
        assert (search.status_code, search.json()["code"]) == (409, "mention_type_unavailable")
    finally:
        await (await get_database()).set_db_mention_type_available(system.key, True)
        await _delete_agent(agent_id)


async def test_agent_assignment_edits_the_stored_selection(client: AsyncClient) -> None:
    _act_as(_admin())
    open_agent, _ = await _create_agent()
    created = await _create(client)
    listed_agent, _name = await _create_agent({"mention_type_keys": [created["name"]]})
    try:
        all_types = (await client.get("/api/v1/mention-types")).json()
        catalog_keys = [item["name"] for item in all_types]
        # An agent without a selection is assigned every type, including ones created later.
        assigned = await client.get(f"/api/v1/agents/{open_agent}/mention-types")
        assert assigned.status_code == 200, assigned.text
        assert [item["name"] for item in assigned.json()] == catalog_keys
        assert set(assigned.json()[0]) == _SUMMARY_FIELDS

        detail = (await client.get(f"/api/v1/mention-types/{created['id']}")).json()
        assert {open_agent, listed_agent} <= {agent["id"] for agent in detail["agents"]}

        removed = await client.delete(f"/api/v1/agents/{open_agent}/mention-types/{created['id']}")
        assert removed.status_code == 204, removed.text
        assert await _selection(open_agent) == [key for key in catalog_keys if key != created["name"]]
        again = await client.delete(f"/api/v1/agents/{open_agent}/mention-types/{created['id']}")
        assert again.status_code == 204
        assert created["name"] not in [
            item["name"] for item in (await client.get(f"/api/v1/agents/{open_agent}/mention-types")).json()
        ]
        not_assigned = await client.get(
            f"/api/v1/agents/{open_agent}/mention-types/{created['id']}/search", params={"q": "ada"}
        )
        assert (not_assigned.status_code, not_assigned.json()["code"]) == (409, "mention_type_not_assigned")

        put = await client.put(f"/api/v1/agents/{open_agent}/mention-types/{created['id']}")
        assert put.status_code == 200, put.text
        assert set(put.json()) == _SUMMARY_FIELDS
        assert open_agent in [agent["id"] for agent in put.json()["agents"]]
        assert (await _selection(open_agent))[-1] == created["name"]

        search = await client.get(
            f"/api/v1/agents/{listed_agent}/mention-types/{created['id']}/search", params={"q": "ada"}
        )
        assert search.status_code == 200, search.text
        assert [(item["id"], item["name"]) for item in search.json()] == [("ada", "Ada Smith")]

        missing_agent = str(uuid4())
        unknown = await client.put(f"/api/v1/agents/{missing_agent}/mention-types/{created['id']}")
        assert (unknown.status_code, unknown.json()["code"]) == (404, "agent_not_found")
    finally:
        await _purge(created)
        await _delete_agent(open_agent)
        await _delete_agent(listed_agent)


async def test_create_assigns_agent_ids_atomically_and_delete_unassigns(client: AsyncClient) -> None:
    _act_as(_admin())
    agent_id, _name = await _create_agent({"mention_type_keys": []})
    name = f"contract_{uuid4().hex[:12]}"
    try:
        rejected = await client.post(
            "/api/v1/mention-types",
            json={"name": name, "label": "Contract", "source_config": _OPTIONS, "agent_ids": [agent_id, str(uuid4())]},
        )
        assert (rejected.status_code, rejected.json()["code"]) == (404, "agent_not_found")
        assert (await client.get("/api/v1/mention-types", params={"name": name})).json() == []
        assert await _selection(agent_id) == []

        created = await _create(client, name=name, agent_ids=[agent_id])
        assert await _selection(agent_id) == [name]
        assert agent_id in [agent["id"] for agent in created["agents"]]

        deleted = await client.delete(f"/api/v1/mention-types/{created['id']}")
        assert deleted.status_code == 204, deleted.text
        assert await _selection(agent_id) == []
        assert (await client.get(f"/api/v1/mention-types/{created['id']}")).status_code == 404
    finally:
        await _purge({"name": name})
        await _delete_agent(agent_id)


async def test_saved_mentions_of_an_unavailable_type_still_resolve(client: AsyncClient) -> None:
    _act_as(_admin())
    created = await _create(client)
    try:
        paused = await client.patch(f"/api/v1/mention-types/{created['id']}", json={"available": False})
        assert paused.status_code == 200, paused.text
        resolved = await client.post(
            "/api/v1/mentions/resolve", json={"refs": [{"type": created["name"], "id": "ada"}]}
        )
        assert resolved.status_code == 200, resolved.text
        [result] = resolved.json()["results"]
        assert (result["status"], result["name"]) == ("resolved", "Ada Smith")
    finally:
        await _purge(created)
