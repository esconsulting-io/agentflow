"""Artifact type endpoint contracts through real HTTP and PostgreSQL writes.

Covers the catalog wire shape (summary and detail), UUID path ids with ``?name=`` lookup, authorize-before-load,
``agent_ids`` on create (including rollback), system-type availability-only edits, custom-type PATCH and DELETE,
paused types (readable to every caller, not newly assignable), idempotent agent assignment, ``from-draft`` as a
collection action, and the ``ApiError`` body.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
import os
from uuid import uuid4

from httpx import AsyncClient
import pytest
from sqlalchemy import text

from agentflow_core.catalog_authoring.agent_catalog_store import AgentCatalogStore
from agentflow_core.catalog_authoring.content_catalog_store import ContentCatalogStore
from agentflow_core.database.agent_assignment_store import AgentAssignmentStore
from agentflow_core.database.connection import get_database
from agentflow_core.models.agent_models import AgentConfig
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.integration, pytest.mark.database]

_SUMMARY_FIELDS = {
    "revision",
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
    "owner_scope",
    "archived",
    "label",
    "inline_title",
    "icon",
    "default_status",
    "in_progress_status",
    "actions",
    "action_names",
    "action_metadata",
    "state_actions",
    "event_actions",
    "backend_actions",
    "requires_review",
    "review_resolves_on",
    "supports_streaming",
    "display_mode",
    "auto_open",
    "stream_progress",
    "stream_result",
    "summarizer_name",
    "has_custom_renderer",
    "mdx_source",
    "example_data",
    "required_tools",
    "required_skills",
    "llm_authored",
}
_DETAIL_FIELDS = _SUMMARY_FIELDS | {"body"}
_ADMIN_DENIAL = {
    "code": "permission_denied",
    "message": "Tenant admin permission required for artifact type changes.",
    "details": None,
    "detail": "Tenant admin permission required for artifact type changes.",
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
    return _principal("auth0|artifact-types-member")


async def _create_agent() -> tuple[str, str]:
    """A user agent with a UUID id, as the API creates them; returns ``(id, name)``."""
    agent_id, name = str(uuid4()), f"ArtifactTypeContract{uuid4().hex}"
    await AgentCatalogStore(await get_database()).create_agent(
        AgentConfig(id=agent_id, name=name, description="Artifact type contract agent", is_system_agent=False)
    )
    return agent_id, name


async def _delete_agent(agent_id: str) -> None:
    async with (await get_database()).async_session_factory() as session:
        await session.execute(text("DELETE FROM agents WHERE id = :id"), {"id": agent_id})
        await session.commit()


@pytest.fixture
async def agent(contract_client: AsyncClient) -> AsyncIterator[tuple[str, str]]:
    agent_id, name = await _create_agent()
    try:
        yield agent_id, name
    finally:
        await _delete_agent(agent_id)


async def _purge(artifact_type_id: str) -> None:
    async with (await get_database()).async_session_factory() as session:
        await session.execute(text("DELETE FROM artifacts WHERE id = CAST(:id AS uuid)"), {"id": artifact_type_id})
        await session.commit()


async def _create(contract_client: AsyncClient, **fields) -> dict:
    created = await contract_client.post(
        "/api/v1/artifact-types",
        json={
            "name": f"contract_{uuid4().hex[:12]}",
            "description": "Contract type.",
            "label": "Contract",
            "body": "Emit <contract>...</contract>.",
            **fields,
        },
    )
    assert created.status_code == 201, created.text
    return created.json()


async def _id_by_name(contract_client: AsyncClient, name: str) -> str:
    listed = await contract_client.get("/api/v1/artifact-types", params={"name": name, "include_unavailable": "true"})
    assert listed.status_code == 200, listed.text
    [row] = listed.json()
    return row["id"]


async def test_custom_type_round_trips_through_the_catalog_wire_shape(act_as, contract_client: AsyncClient) -> None:
    act_as(_admin())
    created = await _create(contract_client)
    try:
        assert set(created) == _DETAIL_FIELDS
        assert (created["source"], created["editable"], created["available"], created["agents"]) == (
            "custom",
            True,
            True,
            [],
        )
        assert created["body"] == "Emit <contract>...</contract>."

        listed = await contract_client.get("/api/v1/artifact-types")
        assert listed.status_code == 200, listed.text
        [row] = [item for item in listed.json() if item["id"] == created["id"]]
        assert set(row) == _SUMMARY_FIELDS
        assert await _id_by_name(contract_client, created["name"]) == created["id"]

        detail = await contract_client.get(f"/api/v1/artifact-types/{created['id']}")
        assert detail.status_code == 200, detail.text
        assert detail.json() == created

        # Artifact type ids are UUIDs; a name is not an id.
        by_name = await contract_client.get(f"/api/v1/artifact-types/{created['name']}")
        assert by_name.status_code == 422, by_name.text

        invalid = await contract_client.post(
            "/api/v1/artifact-types",
            json={
                "name": f"invalid_{uuid4().hex[:12]}",
                "description": "Bad review metadata.",
                "label": "Invalid",
                "body": "Emit it.",
                "requires_review": True,
            },
        )
        assert (invalid.status_code, invalid.json()["code"]) == (422, "artifact_type_invalid")
    finally:
        await _purge(created["id"])


@pytest.mark.parametrize("mdx", [False, True])
async def test_custom_artifact_export_recreates_the_renderer_without_grants(
    act_as, contract_client: AsyncClient, mdx: bool
) -> None:
    act_as(_admin())
    fields = (
        {
            "body": None,
            "mdx_source": '@surface summary catalog=basic\n@root\n<Text id="root">{{/title}}</Text>',
            "example_data": {"title": "Example"},
        }
        if mdx
        else {}
    )
    original = await _create(contract_client, **fields)
    clone_id = None
    try:
        changed = await contract_client.patch(
            f"/api/v1/artifact-types/{original['id']}",
            json={"display_mode": "inline", "expected_revision": original["revision"]},
        )
        assert changed.status_code == 200, changed.text
        assert changed.json()["auto_open"] == "never"
        response = await contract_client.get(f"/api/v1/artifact-types/{original['id']}/export")
        assert response.status_code == 200, response.text
        document = response.json()
        assert not {"agent_ids", "id", "created_by_user_id", "owner_scope"} & document.keys()
        clone = await contract_client.post(
            "/api/v1/artifact-types", json={**document, "name": f"copy_{uuid4().hex[:12]}"}
        )
        assert clone.status_code == 201, clone.text
        copied = clone.json()
        clone_id = copied["id"]
        assert copied["agents"] == []
        assert (copied["display_mode"], copied["auto_open"]) == ("inline", "never")
        assert copied["mdx_source"] == original["mdx_source"]
        assert copied["example_data"] == original["example_data"]
        if mdx:
            assert copied["name"] in copied["body"] and original["name"] not in copied["body"]
        else:
            assert copied["body"] == original["body"]
    finally:
        if clone_id:
            await _purge(clone_id)
        await _purge(original["id"])


async def test_non_admins_are_forbidden_before_types_or_agents_are_loaded(
    act_as, contract_client: AsyncClient, agent: tuple[str, str]
) -> None:
    """A non-admin gets the same 403 body for existing and missing types, so it learns nothing."""
    agent_id, _name = agent
    act_as(_admin())
    created = await _create(contract_client)
    missing_type, missing_agent = str(uuid4()), str(uuid4())
    try:
        act_as(_member())
        requests: list[tuple[str, str, dict | None]] = [
            ("POST", "/api/v1/artifact-types/from-draft", {"draft_id": str(uuid4())}),
        ]
        for target in (created["id"], missing_type):
            requests += [
                ("PATCH", f"/api/v1/artifact-types/{target}", {"description": "Changed."}),
                ("PATCH", f"/api/v1/artifact-types/{target}", {"available": False}),
                ("DELETE", f"/api/v1/artifact-types/{target}", None),
            ]
            for target_agent in (agent_id, missing_agent):
                requests += [
                    ("PUT", f"/api/v1/agents/{target_agent}/artifact-types/{target}", None),
                    ("DELETE", f"/api/v1/agents/{target_agent}/artifact-types/{target}", None),
                ]
        for method, url, body in requests:
            response = await contract_client.request(method, url, json=body)
            if method in {"PUT", "DELETE"} and url.startswith("/api/v1/agents/"):
                # Agent assignments are the agent creator's or an admin's; a missing agent is not found.
                expected = (404, "agent_not_found") if missing_agent in url else (403, "agent_configuration_forbidden")
                assert (response.status_code, response.json()["code"]) == expected, (method, url)
                continue
            assert (response.status_code, response.json()) == (
                403,
                {**_ADMIN_DENIAL, "request_id": response.headers["X-Request-ID"]},
            ), (method, url)

        stored = await ContentCatalogStore(await get_database()).get_db_artifact(
            id=created["id"], include_unavailable=True
        )
        assert stored is not None
        assert (stored["description"], stored["available"]) == ("Contract type.", True)
        assert await AgentAssignmentStore(await get_database()).get_artifacts(agent_id) == []

        readable = await contract_client.get(f"/api/v1/artifact-types/{created['id']}")
        assert readable.status_code == 200, readable.text
        assert readable.json()["editable"] is False
    finally:
        await _purge(created["id"])


async def test_missing_resources_return_the_api_error_body(
    act_as, contract_client: AsyncClient, agent: tuple[str, str]
) -> None:
    agent_id, _name = agent
    act_as(_admin())
    missing_type, missing_agent = str(uuid4()), str(uuid4())
    for method, url in [
        ("GET", f"/api/v1/artifact-types/{missing_type}"),
        ("PATCH", f"/api/v1/artifact-types/{missing_type}"),
        ("DELETE", f"/api/v1/artifact-types/{missing_type}"),
        ("PUT", f"/api/v1/agents/{agent_id}/artifact-types/{missing_type}"),
        ("DELETE", f"/api/v1/agents/{agent_id}/artifact-types/{missing_type}"),
    ]:
        response = await contract_client.request(method, url, json={"available": True} if method == "PATCH" else None)
        assert (response.status_code, response.json()) == (
            404,
            {
                "code": "artifact_type_not_found",
                "message": f"Artifact type '{missing_type}' not found.",
                "details": {"artifact_type_id": missing_type},
                "request_id": response.headers["X-Request-ID"],
                "detail": {
                    "code": "artifact_type_not_found",
                    "error_code": "artifact_type_not_found",
                    "message": f"Artifact type '{missing_type}' not found.",
                    "artifact_type_id": missing_type,
                },
            },
        ), (method, url)
    unknown_agent = await contract_client.get(f"/api/v1/agents/{missing_agent}/artifact-types")
    assert (unknown_agent.status_code, unknown_agent.json()["code"]) == (404, "agent_not_found")
    missing_draft = str(uuid4())
    draft = await contract_client.post("/api/v1/artifact-types/from-draft", json={"draft_id": missing_draft})
    assert (draft.status_code, draft.json()) == (
        404,
        {
            "code": "artifact_type_draft_not_found",
            "message": "Artifact draft not found.",
            "request_id": draft.headers["X-Request-ID"],
            "details": {"draft_id": missing_draft},
            "detail": {
                "code": "artifact_type_draft_not_found",
                "error_code": "artifact_type_draft_not_found",
                "message": "Artifact draft not found.",
                "draft_id": missing_draft,
            },
        },
    )


async def test_create_assigns_agent_ids_atomically(
    act_as, contract_client: AsyncClient, agent: tuple[str, str]
) -> None:
    agent_id, agent_name = agent
    db = await get_database()
    act_as(_admin())
    rolled_back_name = f"rollback_{uuid4().hex[:12]}"
    missing_agent = str(uuid4())
    rejected = await contract_client.post(
        "/api/v1/artifact-types",
        json={
            "name": rolled_back_name,
            "description": "Never saved.",
            "label": "Never",
            "body": "Never saved.",
            "agent_ids": [agent_id, missing_agent],
        },
    )
    assert (rejected.status_code, rejected.json()) == (
        404,
        {
            "code": "agent_not_found",
            "message": f"Agents not found: {missing_agent}.",
            "details": {"agent_ids": [missing_agent]},
            "request_id": rejected.headers["X-Request-ID"],
            "detail": {
                "code": "agent_not_found",
                "error_code": "agent_not_found",
                "message": f"Agents not found: {missing_agent}.",
                "agent_ids": [missing_agent],
            },
        },
    )
    async with db.async_session_factory() as session:
        assert (
            await session.scalar(text("SELECT count(*) FROM artifacts WHERE name = :name"), {"name": rolled_back_name})
        ) == 0
    assert await AgentAssignmentStore(db).get_artifacts(agent_id) == []

    created = await _create(contract_client, agent_ids=[agent_id])
    try:
        assert created["agents"] == [{"id": agent_id, "name": agent_name}]
        assert await AgentAssignmentStore(db).get_artifacts(agent_id) == [created["id"]]
        assigned = await contract_client.get(f"/api/v1/agents/{agent_id}/artifact-types")
        assert assigned.status_code == 200, assigned.text
        assert [(row["id"], set(row)) for row in assigned.json()] == [(created["id"], _SUMMARY_FIELDS)]

        duplicate = await contract_client.post(
            "/api/v1/artifact-types",
            json={"name": created["name"], "description": "Same.", "label": "Same", "body": "Same."},
        )
        assert (duplicate.status_code, duplicate.json()["code"]) == (409, "artifact_type_name_taken")
        repeated_agent = await contract_client.post(
            "/api/v1/artifact-types",
            json={
                "name": f"repeat_{uuid4().hex[:12]}",
                "description": "Repeated.",
                "label": "Repeated",
                "body": "Repeated.",
                "agent_ids": [agent_id, agent_id],
            },
        )
        assert repeated_agent.status_code == 422, repeated_agent.text
    finally:
        await _purge(created["id"])


async def test_agent_assignment_is_idempotent(act_as, contract_client: AsyncClient, agent: tuple[str, str]) -> None:
    agent_id, agent_name = agent
    db = await get_database()
    act_as(_admin())
    created = await _create(contract_client)
    path = f"/api/v1/agents/{agent_id}/artifact-types/{created['id']}"
    try:
        never_assigned = await contract_client.delete(path)
        assert (never_assigned.status_code, never_assigned.content) == (204, b"")

        for _ in range(2):
            assigned = await contract_client.put(path)
            assert assigned.status_code == 200, assigned.text
            assert set(assigned.json()) == _SUMMARY_FIELDS
            assert (assigned.json()["id"], assigned.json()["agents"]) == (
                created["id"],
                [{"id": agent_id, "name": agent_name}],
            )
        assert await AgentAssignmentStore(db).get_artifacts(agent_id) == [created["id"]]

        for _ in range(2):
            removed = await contract_client.delete(path)
            assert (removed.status_code, removed.content) == (204, b"")
        assert await AgentAssignmentStore(db).get_artifacts(agent_id) == []
        assert (await contract_client.get(f"/api/v1/agents/{agent_id}/artifact-types")).json() == []
    finally:
        await _purge(created["id"])


async def test_paused_types_stay_readable_and_assigned_but_cannot_be_newly_assigned(
    act_as, contract_client: AsyncClient, agent: tuple[str, str]
) -> None:
    agent_id, _name = agent
    act_as(_admin())
    created = await _create(contract_client, agent_ids=[agent_id])
    other_agent, _other_name = await _create_agent()
    try:
        paused = await contract_client.patch(f"/api/v1/artifact-types/{created['id']}", json={"available": False})
        assert paused.status_code == 200, paused.text
        assert paused.json()["available"] is False

        assert created["id"] not in [row["id"] for row in (await contract_client.get("/api/v1/artifact-types")).json()]
        assert (await contract_client.get(f"/api/v1/agents/{agent_id}/artifact-types")).json() == []
        retained = await contract_client.get(
            f"/api/v1/agents/{agent_id}/artifact-types", params={"include_unavailable": "true"}
        )
        assert [(row["id"], row["available"]) for row in retained.json()] == [(created["id"], False)]

        blocked = await contract_client.put(f"/api/v1/agents/{other_agent}/artifact-types/{created['id']}")
        assert (blocked.status_code, blocked.json()["code"]) == (409, "artifact_type_unavailable")
        assert await AgentAssignmentStore(await get_database()).get_artifacts(other_agent) == []

        # Saved artifacts of a paused type still render, so every caller can read it.
        act_as(_member())
        member_rows = await contract_client.get(
            "/api/v1/artifact-types", params={"name": created["name"], "include_unavailable": "true"}
        )
        assert [row["available"] for row in member_rows.json()] == [False]
        member_detail = await contract_client.get(f"/api/v1/artifact-types/{created['id']}")
        assert (member_detail.status_code, member_detail.json()["available"]) == (200, False)
    finally:
        await _delete_agent(other_agent)
        await _purge(created["id"])


async def test_system_types_accept_only_availability_changes(act_as, contract_client: AsyncClient) -> None:
    act_as(_admin())
    type_id = await _id_by_name(contract_client, "report")
    before = await ContentCatalogStore(await get_database()).get_db_artifact(id=type_id, include_unavailable=True)
    assert before is not None
    try:
        for change in ({"description": "Rewritten."}, {"available": False, "label": "Rewritten"}):
            rejected = await contract_client.patch(f"/api/v1/artifact-types/{type_id}", json=change)
            assert (rejected.status_code, rejected.json()) == (
                409,
                {
                    "code": "artifact_type_not_editable",
                    "message": "Artifact type 'report' is a system artifact type; only its availability can change.",
                    "details": None,
                    "request_id": rejected.headers["X-Request-ID"],
                    "detail": "Artifact type 'report' is a system artifact type; only its availability can change.",
                },
            )
        undeletable = await contract_client.delete(f"/api/v1/artifact-types/{type_id}")
        assert (undeletable.status_code, undeletable.json()["code"]) == (409, "artifact_type_not_editable")
        assert (
            await ContentCatalogStore(await get_database()).get_db_artifact(id=type_id, include_unavailable=True)
            == before
        )

        paused = await contract_client.patch(f"/api/v1/artifact-types/{type_id}", json={"available": False})
        assert paused.status_code == 200, paused.text
        assert (paused.json()["available"], paused.json()["source"], paused.json()["editable"]) == (
            False,
            "system",
            False,
        )
    finally:
        restored = await contract_client.patch(f"/api/v1/artifact-types/{type_id}", json={"available": True})
        assert restored.status_code == 200, restored.text


async def test_custom_type_patch_updates_definition_and_availability_then_delete_returns_204(
    act_as,
    contract_client: AsyncClient,
) -> None:
    act_as(_admin())
    created = await _create(contract_client)
    try:
        empty = await contract_client.patch(f"/api/v1/artifact-types/{created['id']}", json={})
        assert empty.status_code == 422, empty.text
        updated = await contract_client.patch(
            f"/api/v1/artifact-types/{created['id']}",
            json={"label": "Renamed", "body": "Emit <renamed/>.", "available": False},
        )
        assert updated.status_code == 200, updated.text
        assert (updated.json()["label"], updated.json()["body"], updated.json()["available"]) == (
            "Renamed",
            "Emit <renamed/>.",
            False,
        )

        removed = await contract_client.delete(f"/api/v1/artifact-types/{created['id']}")
        assert (removed.status_code, removed.content) == (204, b"")
        gone = await contract_client.get(f"/api/v1/artifact-types/{created['id']}")
        assert (gone.status_code, gone.json()["code"]) == (404, "artifact_type_not_found")
        assert created["id"] not in [
            row["id"]
            for row in (
                await contract_client.get("/api/v1/artifact-types", params={"include_unavailable": "true"})
            ).json()
        ]
    finally:
        await _purge(created["id"])


async def test_deleted_types_are_listed_only_with_include_archived_and_stay_read_only(
    act_as, contract_client: AsyncClient, agent: tuple[str, str]
) -> None:
    """Saved artifacts of a deleted custom type keep rendering: the list returns it on request, nothing else does."""
    agent_id, _name = agent
    act_as(_admin())
    created = await _create(contract_client)
    try:
        assert created["archived"] is False
        removed = await contract_client.delete(f"/api/v1/artifact-types/{created['id']}")
        assert removed.status_code == 204, removed.text

        params = {"name": created["name"], "include_unavailable": "true"}
        assert (await contract_client.get("/api/v1/artifact-types", params=params)).json() == []
        act_as(_member())
        archived = await contract_client.get("/api/v1/artifact-types", params={**params, "include_archived": "true"})
        assert archived.status_code == 200, archived.text
        [row] = archived.json()
        assert set(row) == _SUMMARY_FIELDS
        assert (row["id"], row["archived"], row["editable"], row["mdx_source"], row["label"]) == (
            created["id"],
            True,
            False,
            None,
            "Contract",
        )

        act_as(_admin())
        for method, url, body in [
            ("GET", f"/api/v1/artifact-types/{created['id']}", None),
            ("PATCH", f"/api/v1/artifact-types/{created['id']}", {"available": False}),
            ("DELETE", f"/api/v1/artifact-types/{created['id']}", None),
            ("PUT", f"/api/v1/agents/{agent_id}/artifact-types/{created['id']}", None),
        ]:
            response = await contract_client.request(method, url, json=body)
            assert (response.status_code, response.json()["code"]) == (404, "artifact_type_not_found"), (method, url)
        assert await AgentAssignmentStore(await get_database()).get_artifacts(agent_id) == []
    finally:
        await _purge(created["id"])


async def test_catalog_mutations_roll_back_when_audit_fails_and_persist_content_free_evidence(
    act_as, contract_client: AsyncClient, agent: tuple[str, str], monkeypatch
) -> None:
    from agentflow_core.app.endpoints import artifact_types

    act_as(_admin())
    db = await get_database()
    real_audit = artifact_types.record_catalog_mutation
    created = await _create(contract_client)
    resource_id = created["id"]
    agent_id = agent[0]
    base = f"/api/v1/artifact-types/{resource_id}"
    assignment = f"/api/v1/agents/{agent_id}/artifact-types/{resource_id}"

    async def audit_unavailable(*_args, **_kwargs):
        raise RuntimeError("controlled catalog audit outage")

    async def fails_without_audit(method: str, path: str, payload=None):
        monkeypatch.setattr(artifact_types, "record_catalog_mutation", audit_unavailable)
        try:
            with pytest.raises(RuntimeError, match="controlled catalog audit outage"):
                await contract_client.request(method, path, json=payload)
        finally:
            monkeypatch.setattr(artifact_types, "record_catalog_mutation", real_audit)

    async def state():
        async with db.async_session_factory() as session:
            catalog = (
                await session.execute(
                    text("SELECT label, (archived_at IS NULL) AS is_active FROM artifacts WHERE id=CAST(:id AS uuid)"),
                    {"id": resource_id},
                )
            ).one()
            assigned = await session.scalar(
                text(
                    "SELECT count(*) FROM agent_artifacts WHERE artifact_id=CAST(:id AS uuid) AND "
                    "agent_id=:agent AND archived_at IS NULL"
                ),
                {"id": resource_id, "agent": agent_id},
            )
            return catalog.label, catalog.is_active, assigned

    try:
        attempted_name = f"failed_{uuid4().hex}"
        await fails_without_audit(
            "POST",
            "/api/v1/artifact-types",
            {
                "name": attempted_name,
                "description": "Private description",
                "label": "Private label",
                "body": "Private creation instructions",
                "agent_ids": [agent_id],
            },
        )
        async with db.async_session_factory() as session:
            assert (
                await session.scalar(text("SELECT count(*) FROM artifacts WHERE name=:name"), {"name": attempted_name})
                == 0
            )
        await fails_without_audit("PATCH", base, {"label": "Private edited label", "body": "Private edited source"})
        assert await state() == (created["label"], True, 0)
        await fails_without_audit("DELETE", base)
        assert await state() == (created["label"], True, 0)
        await fails_without_audit("PUT", assignment)
        assert await state() == (created["label"], True, 0)
        assigned = await contract_client.put(assignment)
        assert assigned.status_code == 200, assigned.text
        await fails_without_audit("DELETE", assignment)
        assert await state() == (created["label"], True, 1)
        assert (await contract_client.delete(assignment)).status_code == 204
        assert (await contract_client.patch(base, json={"label": "Updated"})).status_code == 200
        assert (await contract_client.delete(base)).status_code == 204
        async with db.async_session_factory() as session:
            events = (
                await session.execute(
                    text(
                        'SELECT actor_user_id, action, "before", "after" FROM admin_audit_events '
                        "WHERE resource_id=:id ORDER BY created_at, id"
                    ),
                    {"id": resource_id},
                )
            ).all()
        assert [item.action for item in events] == [
            "artifact_type.create",
            "artifact_type.assign",
            "artifact_type.unassign",
            "artifact_type.update",
            "artifact_type.archive",
        ]
        assert all(item.actor_user_id == _admin().user_id for item in events)
        for item in events:
            for snapshot in (item.before, item.after):
                if snapshot is not None:
                    assert set(snapshot) <= {"name", "available", "revision", "agent_ids", "definition_sha256"}
                    assert len(snapshot["definition_sha256"]) == 64
    finally:
        await _purge(resource_id)
