"""Real Redis proves view acknowledgments cannot cross tenant, user or browser scope."""

import asyncio
from uuid import UUID, uuid4

import pytest
from redis.asyncio import Redis

from agentflow_core.artifacts import artifact_view_service as views
from agentflow_core.artifacts.view_models import ViewOutcome, ViewReceipt, ViewRegistration, ViewTarget
from tests.fixtures.prerequisites import require_session_redis_url

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]


@pytest.fixture
async def view_storage(monkeypatch):
    redis_url = require_session_redis_url("cross-worker view coordination runs against a real Redis")
    client = Redis.from_url(redis_url, decode_responses=True)
    await client.ping()

    async def redis_client():
        return client

    monkeypatch.setattr(views, "get_shared_redis", redis_client)
    monkeypatch.setattr(views, "get_blocking_redis", redis_client)
    tenant = f"view-test-{uuid4()}"
    try:
        yield tenant
    finally:
        keys = [key async for key in client.scan_iter(match=views._key(tenant, "*", "*"))]
        if keys:
            await client.delete(*keys)
        await client.aclose()


async def test_scoped_view_receipt_is_single_use_and_returns_observed_state(view_storage):
    tenant = view_storage
    target = ViewTarget(
        kind="Map",
        artifact_id="art_map",
        component_id="office-map",
        incarnation=uuid4(),
        interaction_revision=0,
        definition_hash="a" * 64,
        updated_at="2026-10-18T20:00:00+00:00",
    )
    registration = ViewRegistration(conversation_id="conv_map", targets=[target])
    first = await views.register_viewer(tenant, "user-a", registration)
    second = await views.register_viewer(tenant, "user-a", registration)
    request = await views.create_view_request(
        tenant, str(first.viewer_id), "conv_map", target, "map.set_view", {"lat": 38.9, "lng": -77.0, "zoom": 12}
    )
    command_id = UUID(request["command_id"])
    outcome = ViewOutcome(status="applied", observed={"lat": 38.9, "lng": -77.0, "zoom": 12})
    valid = ViewReceipt(**first.model_dump(), outcome=outcome)
    with pytest.raises(PermissionError):
        await views.acknowledge_view(tenant, "user-a", command_id, ViewReceipt(**second.model_dump(), outcome=outcome))
    with pytest.raises(PermissionError):
        await views.acknowledge_view(tenant, "user-b", command_id, valid)
    with pytest.raises(PermissionError):
        await views.acknowledge_view(tenant, "user-a", command_id, valid.model_copy(update={"token": "incorrect" * 5}))
    assert await views.acknowledge_view(tenant + "-other", "user-a", command_id, valid) is False
    waiter = asyncio.create_task(views.wait_view_response(tenant, str(command_id)))
    assert await views.acknowledge_view(tenant, "user-a", command_id, valid) is True
    assert (await waiter).model_dump() == outcome.model_dump()
    assert await views.acknowledge_view(tenant, "user-a", command_id, valid) is False
    later = await views.create_view_request(tenant, str(first.viewer_id), "conv_map", target, "map.fit_locations", {})
    assert later["sequence"] > request["sequence"]
    await views.discard_view_request(tenant, later["command_id"])
    assert await views.acknowledge_view(tenant, "user-a", UUID(later["command_id"]), valid) is False
    await views.discard_view_request(tenant, str(command_id))


async def test_native_tool_discovers_two_maps_and_does_not_finish_until_viewer_response(view_storage, monkeypatch):
    from copy import deepcopy
    from datetime import datetime, timezone
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from agentflow_core.artifacts.catalog import Artifact
    from agentflow_core.artifacts.custom_renderer import CustomArtifactDefinition
    from agentflow_core.bundled.tools.internal import interact_artifact as module
    from agentflow_core.bundled.tools.internal.read_artifact import read_artifact
    from agentflow_core.database.base import ArtifactData
    from agentflow_core.execution.runtime_context import RuntimeContext
    from agentflow_core.models.executable import EventType
    from agentflow_core.runtime_resources import view_controls
    from agentflow_core.tool_results.result_bounding import tool_result_budget_tokens
    from agentflow_core.tools.runtime_context import build_tool_runtime_context

    source = (
        '@surface offices catalog=basic\n@root\n<Column id="layout">'
        '<Map id="offices" title="Offices" markers="{{/places}}" basemap="light" />'
        '<Map id="customers" title="Customers" markers="{{/clients}}" basemap="light" />'
        '<Image id="satellite" src="https://example.com/satellite.png" alt="Dated satellite view" /></Column>'
    )
    content = {
        "places": [{"id": "tokyo", "lat": 35.6, "lng": 139.6}],
        "clients": [{"id": "dc", "lat": 38.9, "lng": -77.0}],
    }
    CustomArtifactDefinition.model_validate({"mdx": {"source": source, "catalog_id": "basic"}, "example_data": content})
    original = deepcopy(content)
    artifact = ArtifactData(
        id="art_two",
        conversation_id="conv_two",
        artifact_type="custom_artifact_viewqa",
        content=content,
        updated_at=datetime.now(timezone.utc),
    )
    spec = Artifact(
        id=str(uuid4()),
        name=artifact.artifact_type,
        description="QA",
        label="QA",
        icon="map_pin",
        body="",
        default_status="Draft",
        in_progress_status="",
        mdx_source=source,
        example_data=content,
    )
    import hashlib

    targets = [
        ViewTarget(
            kind="Map",
            artifact_id=artifact.id,
            component_id=component,
            incarnation=uuid4(),
            interaction_revision=0,
            updated_at=artifact.updated_at.isoformat(),
            definition_hash=hashlib.sha256(source.encode()).hexdigest(),
        )
        for component in ("offices", "customers")
    ]
    credential = await views.register_viewer(
        view_storage, "user-a", ViewRegistration(conversation_id="conv_two", targets=targets)
    )
    storage = SimpleNamespace(verify_conversation_access=AsyncMock(return_value=True))
    monkeypatch.setattr(module, "ConversationGrantStore", lambda owner: owner)
    monkeypatch.setattr(module, "get_database", AsyncMock(return_value=storage))
    monkeypatch.setattr(
        "agentflow_core.bundled.tools.internal.read_artifact.ConversationGrantStore", lambda owner: owner
    )
    monkeypatch.setattr(
        "agentflow_core.bundled.tools.internal.read_artifact.get_database", AsyncMock(return_value=storage)
    )
    monkeypatch.setattr(view_controls, "get_database", AsyncMock(return_value=storage))
    monkeypatch.setattr(
        "agentflow_core.runtime_resources.artifacts.list_runtime_artifacts", AsyncMock(return_value=[spec])
    )
    monkeypatch.setattr(module.ArtifactService, "get_artifact", AsyncMock(return_value=artifact))
    runtime = build_tool_runtime_context(
        call_id="call-view",
        conversation_id="conv_two",
        agent_id="MainAgent",
        tenant_id=view_storage,
        user_id="user-a",
        request_context=RuntimeContext(
            memory_enabled=True, artifact_viewer_id=str(credential.viewer_id), interactive_client=True
        ),
        result_model="anthropic/claude-sonnet-4-5",
        result_budget_tokens=tool_result_budget_tokens("anthropic/claude-sonnet-4-5"),
    )
    page = await read_artifact(artifact.id, runtime=runtime)
    assert [item["component_id"] for item in page["view_components"]] == ["offices", "customers"]
    assert page["content"]["places"][0]["id"] == "tokyo"
    events = module.interact_artifact.get().run(
        runtime=runtime,
        call_id="call-view",
        stream=True,
        verbose=True,
        input='{"artifact_id":"art_two","component_id":"offices","operation":"map.select_point","arguments":{"point_id":"tokyo"}}',
    )
    collected = []
    async for event in events:
        collected.append(event)
        if (
            event.type == EventType.DELTA
            and isinstance(event.content, dict)
            and event.content.get("type") == "artifact_view_command"
        ):
            command = event.content
            assert command["component_id"] == "offices"
            assert not any(item.type == EventType.END for item in collected)
            image = targets[0].model_copy(update={"kind": "Image", "component_id": "satellite"})
            await views.refresh_viewer(
                view_storage,
                "user-a",
                credential,
                ViewRegistration(conversation_id=artifact.conversation_id, targets=[*targets, image]),
            )
            assert await views.acknowledge_view(
                view_storage,
                "user-a",
                UUID(command["command_id"]),
                ViewReceipt(
                    **credential.model_dump(),
                    outcome=ViewOutcome(
                        status="applied",
                        observed={
                            "lat": 35.6,
                            "lng": 139.6,
                            "zoom": 12,
                            "basemap": "light",
                            "selected_point_id": "tokyo",
                        },
                    ),
                ),
            )
    end = [event for event in collected if event.type == EventType.END][-1]
    assert end.content["result"]["status"] == "applied"
    assert end.content["result"]["observed"]["selected_point_id"] == "tokyo"
    assert [item["component_id"] for item in end.content["result"]["view_components"]] == [
        "offices",
        "customers",
        "satellite",
    ]
    assert end.content["result"]["view_operations"]["artifact.inspect"]["type"] == "object"
    assert artifact.content == original
    file_id = str(uuid4())
    inspected = []
    async for result in module.interact_artifact(artifact.id, "offices", "artifact.inspect", {}, runtime=runtime):
        inspected.append(result)
        if result.get("type") == "artifact_view_command":
            await views.acknowledge_view(
                view_storage,
                "user-a",
                UUID(result["command_id"]),
                ViewReceipt(
                    **credential.model_dump(),
                    outcome=ViewOutcome(
                        status="applied",
                        observed={
                            "file_id": file_id,
                            "caption": "Offices map",
                            "captured_at": datetime.now(timezone.utc).isoformat(),
                        },
                    ),
                ),
            )
    assert inspected[-1]["type"] == "tool_images"
    assert inspected[-1]["images"] == [{"file_id": file_id, "caption": "Offices map"}]
    assert artifact.content == original

    from agentflow_core.exceptions import ToolError

    with pytest.raises(ToolError, match="Point ID is not in this map"):
        async for _ in module.interact_artifact(
            artifact.id, "offices", "map.select_point", {"point_id": "dc"}, runtime=runtime
        ):
            pass
    with pytest.raises(ToolError, match="Unsupported view operation"):
        async for _ in module.interact_artifact(artifact.id, "offices", "map.panorama", {}, runtime=runtime):
            pass
    artifact.updated_at = datetime.now(timezone.utc)
    assert [
        item
        async for item in module.interact_artifact(artifact.id, "offices", "map.fit_locations", {}, runtime=runtime)
    ] == [{"status": "unavailable", "artifact_id": artifact.id, "component_id": "offices"}]
    assert artifact.content == original


async def test_http_receipts_reject_wrong_viewer_and_invalid_outcomes(view_storage, monkeypatch):
    from unittest.mock import AsyncMock

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from agentflow_core.app.endpoints import artifact_views as routes
    from tests.fixtures.principals import authenticated_principal_fixture

    app = FastAPI()
    app.include_router(routes.router)
    principal = authenticated_principal_fixture(user_id="view-http-user", tenant_name=view_storage)
    app.dependency_overrides[routes.get_current_user] = lambda: principal
    app.dependency_overrides[routes.bind_selected_scope_partition] = lambda: None
    access = AsyncMock()
    monkeypatch.setattr(routes, "require_conversation_access", access)
    target = ViewTarget(
        kind="Map",
        artifact_id="art_http",
        component_id="map",
        incarnation=uuid4(),
        interaction_revision=0,
        definition_hash="a" * 64,
        updated_at="2026-10-18T20:00:00+00:00",
    )
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        registration = await client.post(
            "/artifact-views",
            json=ViewRegistration(conversation_id="conv_http", targets=[target]).model_dump(mode="json"),
        )
        assert registration.status_code == 200
        credential = registration.json()
        invalid_view = ViewRegistration(conversation_id="conv_http", targets=[target]).model_dump(mode="json")
        invalid_view["targets"][0]["current_view"] = {"zoom": "invalid"}
        rejected_view = await client.post("/artifact-views", json=invalid_view)
        assert rejected_view.status_code == 422
        assert rejected_view.json() == {"detail": "Invalid artifact viewer state."}
        invalid_view["targets"][0]["current_view"] = None
        invalid_view["targets"][0]["kind"] = "Unsupported"
        assert (await client.post("/artifact-views", json=invalid_view)).status_code == 422
        access.assert_awaited_with("conv_http", principal.user_id, required_access_level="editor")
        refresh = {
            **credential,
            "registration": ViewRegistration(conversation_id="conv_http", targets=[target]).model_dump(mode="json"),
        }
        assert (await client.patch("/artifact-views", json={**refresh, "token": "wrong" * 10})).status_code == 403
        assert (
            await client.patch("/artifact-views", json={**refresh, "registration": invalid_view})
        ).status_code == 422
        refreshed = await client.patch("/artifact-views", json=refresh)
        assert refreshed.status_code == 200 and refreshed.json() == {"refreshed": True}
        command = await views.create_view_request(
            view_storage, credential["viewer_id"], "conv_http", target, "map.fit_locations", {}
        )
        path = f"/artifact-views/{command['command_id']}/respond"
        receipt = {**credential, "outcome": {"status": "unavailable", "observed": {}}}
        wrong = await client.post(path, json={**receipt, "token": "wrong" * 10})
        assert wrong.status_code == 403
        invalid = await client.post(path, json={**receipt, "outcome": {"status": "invented"}})
        assert invalid.status_code == 422
        accepted = await client.post(path, json=receipt)
        assert accepted.status_code == 200 and accepted.json() == {"accepted": True}
        duplicate = await client.post(path, json=receipt)
        assert duplicate.status_code == 409
        assert (await views.wait_view_response(view_storage, command["command_id"])).status == "unavailable"
        await views.discard_view_request(view_storage, command["command_id"])


async def test_viewer_refresh_adds_new_visuals_only_for_the_same_authorized_viewer(view_storage):
    target = ViewTarget(
        kind="Image",
        artifact_id="art_visual",
        component_id="satellite",
        incarnation=uuid4(),
        interaction_revision=0,
        definition_hash="a" * 64,
        updated_at="2026-10-19T12:00:00Z",
    )
    credential = await views.register_viewer(
        view_storage, "user-a", ViewRegistration(conversation_id="conv_visual", targets=[])
    )
    refreshed = ViewRegistration(conversation_id="conv_visual", targets=[target])
    with pytest.raises(PermissionError):
        await views.refresh_viewer(view_storage, "user-b", credential, refreshed)
    with pytest.raises(PermissionError):
        await views.refresh_viewer(
            view_storage, "user-a", credential.model_copy(update={"token": "incorrect" * 5}), refreshed
        )
    with pytest.raises(PermissionError):
        await views.refresh_viewer(
            view_storage, "user-a", credential, refreshed.model_copy(update={"conversation_id": "conv_other"})
        )
    assert await views.refresh_viewer(view_storage, "user-a", credential, refreshed) is True
    viewer = await views.get_viewer(view_storage, "user-a", str(credential.viewer_id), "conv_visual")
    assert viewer["targets"] == [target.model_dump(mode="json")]
