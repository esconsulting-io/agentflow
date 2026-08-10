"""Tests for ``GET /artifact-types`` — the catalog list payload.

The catalog keeps agent bindings for assignment consumers even though the
Artifact settings table no longer renders them. Names must arrive sorted,
with an empty list for unbound types.
"""

from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import HTTPException
from pydantic import ValidationError
import pytest
from sqlalchemy.exc import IntegrityError

from app.endpoints import (
    artifact_types as artifact_types_endpoint,
    artifacts as artifacts_endpoint,
    shared as shared_endpoint,
)
from framework.artifacts import Artifact, specs as artifact_specs
from framework.artifacts.defaults import (
    artifact_id_for,
    default_artifact_ids_for_new_agents,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_CATALOG_UPDATED_AT = datetime(2026, 1, 1, tzinfo=timezone.utc)


def _spec(
    *,
    id: str,
    name: str,
    actions: dict[str, str | None] | None = None,
    requires_review: bool = False,
    review_resolves_on: tuple[str, ...] = (),
    available: bool = True,
    created_by_user_id: str | None = None,
    render_spec: dict | None = None,
    example_content: dict | None = None,
    updated_at: datetime | None = None,
    body: str = "",
) -> Artifact:
    return Artifact(
        id=id,
        name=name,
        description=f"{name} description",
        body=body,
        label=name.title(),
        icon="sparkles",
        default_status="Draft",
        in_progress_status="",
        actions=dict(actions or {}),
        requires_review=requires_review,
        review_resolves_on=review_resolves_on,
        render_spec=render_spec,
        example_content=example_content,
        available=available,
        created_by_user_id=created_by_user_id,
        updated_at=updated_at,
    )


def _custom_render_spec() -> dict:
    return {
        "version": 1,
        "sections": [
            {
                "key": "overview",
                "title": "Overview",
                "fields": [
                    {
                        "key": "health",
                        "label": "Health",
                        "kind": "status",
                        "options": [
                            {"value": "healthy", "label": "Healthy", "tone": "positive"},
                            {"value": "at_risk", "label": "At risk", "tone": "warning"},
                        ],
                    }
                ],
            }
        ],
    }


def _custom_example_content() -> dict:
    return {"health": "healthy"}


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
    bound = _spec(id=artifact_id_for("report"), name="report")
    unbound = _spec(id="22222222-3333-4444-5555-666666666666", name="email_draft")
    multi = _spec(id="33333333-4444-5555-6666-777777777777", name="meeting_recap")

    async def _list_artifacts(*, db, include_unavailable: bool = False) -> list[Artifact]:
        assert include_unavailable is False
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

    assert [r["name"] for r in response] == ["report", "email_draft", "meeting_recap"]
    assert response[0]["agents"] == ["AccountAgent"]
    assert response[1]["agents"] == []
    assert response[2]["agents"] == ["MainAgent", "ResearchAgent"]
    assert [item["origin"] for item in response] == ["system", "system", "system"]
    assert [item["default_for_new_agent"] for item in response] == [True, False, False]


def test_new_agent_artifact_defaults_are_the_curated_product_set() -> None:
    expected_names = (
        "draft_artifact_renderer",
        "draft_plan",
        "draft_skill",
        "html_canvas",
        "magazine",
        "model_council",
        "model_election",
        "motion_html_canvas",
        "report",
    )
    assert default_artifact_ids_for_new_agents() == [artifact_id_for(name) for name in expected_names]


def test_artifact_type_requests_reject_retired_canvas_display_mode() -> None:
    with pytest.raises(ValidationError):
        artifact_types_endpoint.ArtifactTypeCreateRequest(
            name="canvas_artifact",
            description="Canvas artifact",
            label="Canvas artifact",
            display_mode="canvas",
        )

    with pytest.raises(ValidationError):
        artifact_types_endpoint.ArtifactTypeUpdateRequest(display_mode="canvas")


def test_artifact_type_requests_reject_retired_enabled_field() -> None:
    with pytest.raises(ValidationError):
        artifact_types_endpoint.ArtifactTypeCreateRequest(
            name="custom_summary",
            description="Summarize a customer record.",
            label="Customer summary",
            enabled=True,
        )

    with pytest.raises(ValidationError):
        artifact_types_endpoint.ArtifactTypeAvailabilityUpdate(enabled=True)


@pytest.mark.parametrize("available", ["true", 1])
def test_artifact_type_requests_reject_non_boolean_availability(available: object) -> None:
    with pytest.raises(ValidationError):
        artifact_types_endpoint.ArtifactTypeCreateRequest(
            name="custom_summary",
            description="Summarize a customer record.",
            label="Customer summary",
            available=available,
        )

    with pytest.raises(ValidationError):
        artifact_types_endpoint.ArtifactTypeAvailabilityUpdate(available=available)


def test_artifact_type_requests_reject_names_that_are_not_xml_tags() -> None:
    with pytest.raises(ValidationError):
        artifact_types_endpoint.ArtifactTypeCreateRequest(
            name="2026_summary",
            description="Summarize the year.",
            label="2026 summary",
        )


@pytest.mark.parametrize("field", ["description", "label"])
def test_artifact_type_requests_reject_blank_required_text(field: str) -> None:
    create_values = {
        "name": "custom_summary",
        "description": "Summarize a customer record.",
        "label": "Customer summary",
        field: "   ",
    }
    with pytest.raises(ValidationError):
        artifact_types_endpoint.ArtifactTypeCreateRequest(**create_values)

    with pytest.raises(ValidationError):
        artifact_types_endpoint.ArtifactTypeUpdateRequest(**{field: "   "})


@pytest.mark.parametrize("request_type", ["create", "update"])
def test_artifact_type_mutations_do_not_accept_renderer_definitions(request_type: str) -> None:
    request = (
        {
            "name": "renewal_brief",
            "description": "Summarize a renewal.",
            "label": "Renewal brief",
            "render_spec": _custom_render_spec(),
            "example_content": _custom_example_content(),
        }
        if request_type == "create"
        else {
            "render_spec": _custom_render_spec(),
            "example_content": _custom_example_content(),
        }
    )
    model = (
        artifact_types_endpoint.ArtifactTypeCreateRequest
        if request_type == "create"
        else artifact_types_endpoint.ArtifactTypeUpdateRequest
    )
    with pytest.raises(ValidationError, match="Extra inputs are not permitted"):
        model(**request)


@pytest.mark.asyncio
async def test_update_declarative_artifact_rejects_definition_changes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_database():
        return SimpleNamespace()

    async def _get_artifact(_db, _id_or_name: str, *, include_unavailable: bool = False) -> Artifact:
        assert include_unavailable is True
        return _spec(
            id="77777777-8888-9999-aaaa-bbbbbbbbbbbb",
            name="custom_artifact",
            created_by_user_id="auth0|user",
            render_spec=_custom_render_spec(),
            example_content=_custom_example_content(),
        )

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)

    with pytest.raises(HTTPException) as exc:
        await artifact_types_endpoint.update_artifact_type(
            artifact_types_endpoint.ArtifactTypeUpdateRequest(icon="ui-card"),
            id_or_name="custom_artifact",
            current_user=SimpleNamespace(tenant_name="tenant-a"),
        )

    assert exc.value.status_code == 409
    assert "immutable" in exc.value.detail


@pytest.mark.asyncio
async def test_runtime_type_specs_include_unavailable_artifacts(monkeypatch: pytest.MonkeyPatch) -> None:
    unavailable = _spec(id="44444444-5555-6666-7777-888888888888", name="custom_summary", available=False)

    async def _list_artifacts(
        *,
        db,
        include_unavailable: bool = False,
        include_deleted_renderers: bool = False,
    ) -> list[Artifact]:
        assert include_unavailable is True
        assert include_deleted_renderers is True
        return [unavailable]

    async def _get_database():
        return object()

    monkeypatch.setattr(artifacts_endpoint, "_list_artifacts", _list_artifacts)
    monkeypatch.setattr(artifacts_endpoint, "get_database", _get_database)

    response = await artifacts_endpoint.list_artifact_types()

    assert [item["name"] for item in response] == ["custom_summary"]


@pytest.mark.asyncio
async def test_list_endpoint_includes_code_registered_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    event_only = _spec(id="44444444-5555-6666-7777-888888888888", name="event_fixture")
    backend_routed = _spec(
        id="55555555-6666-7777-8888-999999999999",
        name="podcast_episode",
    )

    async def _list_artifacts(*, db, include_unavailable: bool = False) -> list[Artifact]:
        assert include_unavailable is False
        return [event_only, backend_routed]

    monkeypatch.setattr(artifact_types_endpoint, "list_artifacts", _list_artifacts)
    monkeypatch.setitem(
        artifact_specs._EVENT_ACTIONS,
        "event_fixture",
        frozenset({"item_created", "item_deleted", "item_updated"}),
    )
    _patch_db(monkeypatch, {})

    response = await artifact_types_endpoint.get_artifact_types()
    by_name = {item["name"]: item for item in response}

    assert by_name["event_fixture"]["actions"] == {}
    assert by_name["event_fixture"]["action_names"] == ["item_created", "item_deleted", "item_updated"]
    assert by_name["event_fixture"]["event_actions"] == ["item_created", "item_deleted", "item_updated"]
    assert by_name["event_fixture"]["action_metadata"]["item_created"] == {
        "route": "event",
        "triggers_follow_up": False,
    }

    assert by_name["podcast_episode"]["actions"] == {}
    assert by_name["podcast_episode"]["state_actions"] == {}
    assert by_name["podcast_episode"]["backend_actions"] == ["regenerate"]
    assert by_name["podcast_episode"]["action_names"] == ["regenerate"]
    assert by_name["podcast_episode"]["action_metadata"]["regenerate"] == {
        "route": "backend",
        "triggers_follow_up": False,
        "method": "POST",
        "path": "/artifacts/{artifact_id}/podcast-episode/regenerate",
    }


@pytest.mark.asyncio
async def test_list_endpoint_does_not_advertise_missing_db_state_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    backend_routed = _spec(
        id="55555555-6666-7777-8888-999999999999",
        name="podcast_episode",
    )

    async def _list_artifacts(*, db, include_unavailable: bool = False) -> list[Artifact]:
        assert include_unavailable is False
        return [backend_routed]

    monkeypatch.setattr(artifact_types_endpoint, "list_artifacts", _list_artifacts)
    _patch_db(monkeypatch, {})

    response = await artifact_types_endpoint.get_artifact_types()

    assert response[0]["actions"] == {}
    assert response[0]["state_actions"] == {}
    assert response[0]["action_names"] == ["regenerate"]


@pytest.mark.asyncio
async def test_list_endpoint_returns_empty_list_when_no_artifact_types(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _list_artifacts(*, db, include_unavailable: bool = False) -> list[Artifact]:
        assert include_unavailable is False
        return []

    monkeypatch.setattr(artifact_types_endpoint, "list_artifacts", _list_artifacts)
    _patch_db(monkeypatch, {})

    response = await artifact_types_endpoint.get_artifact_types()

    assert response == []


@pytest.mark.asyncio
async def test_detail_endpoint_includes_agents(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", name="event_fixture")

    async def _get_artifact(_db, _id_or_name: str, *, include_unavailable: bool = False) -> Artifact:
        assert include_unavailable is False
        return spec

    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setitem(
        artifact_specs._EVENT_ACTIONS,
        "event_fixture",
        frozenset({"item_created", "item_deleted", "item_updated"}),
    )
    _patch_db(monkeypatch, {spec.id: ["AccountAgent", "ResearchAgent"]})

    response = await artifact_types_endpoint.get_artifact_type_details(id_or_name="event_fixture")

    assert response["agents"] == ["AccountAgent", "ResearchAgent"]
    assert response["body"] == ""
    assert response["name"] == "event_fixture"
    assert response["actions"] == {}
    assert response["action_names"] == ["item_created", "item_deleted", "item_updated"]


@pytest.mark.asyncio
async def test_detail_endpoint_reads_unavailable_artifact_without_admin_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = _spec(
        id="bbbbbbbb-cccc-dddd-eeee-ffffffffffff",
        name="query_result",
        available=False,
        body="Use this artifact to present query results.",
    )

    async def _get_artifact(_db, _id_or_name: str, *, include_unavailable: bool = False) -> Artifact:
        assert _id_or_name == "query_result"
        assert include_unavailable is True
        return spec

    async def _unexpected_admin_guard(_current_user) -> None:
        raise AssertionError("artifact detail reads must not require tenant-admin permission")

    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_admin", _unexpected_admin_guard)
    _patch_db(monkeypatch, {})

    response = await artifact_types_endpoint.get_artifact_type_details(
        id_or_name="query_result",
        include_unavailable=True,
    )

    assert response["name"] == "query_result"
    assert response["available"] is False
    assert response["body"] == "Use this artifact to present query results."


@pytest.mark.asyncio
async def test_manifest_endpoint_returns_generated_artifact_manifests(monkeypatch: pytest.MonkeyPatch) -> None:
    expected = [
        {
            "type": "automation",
            "display": "Automation",
            "actions": ["update"],
            "state": {},
            "preview": True,
        }
    ]

    monkeypatch.setattr(artifact_types_endpoint, "artifact_manifests", lambda: expected)

    assert await artifact_types_endpoint.get_artifact_type_manifests() == expected


@pytest.mark.asyncio
async def test_list_endpoint_passes_include_unavailable_after_admin_guard(monkeypatch: pytest.MonkeyPatch) -> None:
    disabled = _spec(
        id="66666666-7777-8888-9999-aaaaaaaaaaaa",
        name="disabled_artifact",
        available=False,
    )
    admin_checks = 0

    async def _require_artifact_type_admin(_current_user) -> None:
        nonlocal admin_checks
        admin_checks += 1

    async def _list_artifacts(*, db, include_unavailable: bool = False) -> list[Artifact]:
        assert include_unavailable is True
        return [disabled]

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_admin", _require_artifact_type_admin)
    monkeypatch.setattr(artifact_types_endpoint, "list_artifacts", _list_artifacts)
    _patch_db(monkeypatch, {})

    response = await artifact_types_endpoint.get_artifact_types(
        include_unavailable=True,
        current_user=SimpleNamespace(),
    )

    assert admin_checks == 1
    assert response[0]["name"] == "disabled_artifact"
    assert response[0]["available"] is False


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
            return {"id": row_id, "available": available}

        async def get_agent_names_by_artifact(self, ids: list[str]) -> dict[str, list[str]]:
            return {row_id: [] for row_id in ids}

    async def _get_database():
        return _FakeDB()

    async def _get_artifact(_db, _id_or_name: str, *, include_unavailable: bool = False) -> Artifact:
        assert include_unavailable is True
        return _spec(
            id=artifact_id,
            name="custom_artifact",
            available=enabled_state,
            created_by_user_id="auth0|user",
        )

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    runtime_invalidation = AsyncMock()
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "_invalidate_artifact_catalog_caches", lambda _tenant: None)
    monkeypatch.setattr(artifact_types_endpoint, "invalidate_tenant_runtime_caches", runtime_invalidation)

    response = await artifact_types_endpoint.update_artifact_type_availability(
        artifact_types_endpoint.ArtifactTypeAvailabilityUpdate(available=False),
        id_or_name="custom_artifact",
        current_user=SimpleNamespace(tenant_name="tenant-a"),
    )

    assert set_calls == [(artifact_id, False)]
    runtime_invalidation.assert_awaited_once_with(tools=False, operation="artifact type availability update")
    assert response["available"] is False


@pytest.mark.asyncio
async def test_system_artifact_type_update_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    system_spec = _spec(id="88888888-9999-aaaa-bbbb-cccccccccccc", name="system_artifact")

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_database():
        return SimpleNamespace()

    async def _get_artifact(_db, _id_or_name: str, *, include_unavailable: bool = False) -> Artifact:
        assert include_unavailable is True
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
async def test_update_artifact_type_resolves_review_markers_when_review_is_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_id = "77777777-8888-9999-aaaa-bbbbbbbbbbbb"
    initial_spec = _spec(
        id=artifact_id,
        name="custom_artifact",
        actions={"sent": "sent_at"},
        requires_review=True,
        review_resolves_on=("sent",),
        created_by_user_id="auth0|user",
        updated_at=_CATALOG_UPDATED_AT,
    )
    fresh_spec = _spec(
        id=artifact_id,
        name="custom_artifact",
        actions={"sent": "sent_at"},
        requires_review=False,
        created_by_user_id="auth0|user",
        updated_at=_CATALOG_UPDATED_AT,
    )
    updated_ids: list[str] = []
    updated_payloads: list[dict] = []

    class _FakeDB:
        async def update_db_artifact(
            self,
            row_id: str,
            artifact_type: str,
            projector_factory,
            **updates,
        ):
            updated_ids.append(row_id)
            updated_payloads.append(updates)
            assert artifact_type == "custom_artifact"
            projection = projector_factory(
                {
                    "label": fresh_spec.label,
                    "requires_review": fresh_spec.requires_review,
                    "review_resolves_on": fresh_spec.review_resolves_on,
                    "summarizer_name": fresh_spec.summarizer_name,
                    "updated_at": fresh_spec.updated_at,
                }
            )
            assert projection.projector is None
            return {"id": row_id}

        async def get_agent_names_by_artifact(self, ids: list[str]) -> dict[str, list[str]]:
            return {row_id: [] for row_id in ids}

    get_calls = 0

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_database():
        return _FakeDB()

    async def _get_artifact(_db, _id_or_name: str, *, include_unavailable: bool = False) -> Artifact:
        nonlocal get_calls
        assert include_unavailable is True
        get_calls += 1
        return initial_spec if get_calls == 1 else fresh_spec

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setattr(artifact_types_endpoint, "_invalidate_artifact_catalog_caches", lambda _tenant: None)
    response = await artifact_types_endpoint.update_artifact_type(
        artifact_types_endpoint.ArtifactTypeUpdateRequest(
            requires_review=False,
        ),
        id_or_name="custom_artifact",
        current_user=SimpleNamespace(tenant_name="tenant-a"),
    )

    assert updated_ids == [artifact_id]
    assert updated_payloads[0]["review_resolves_on"] == []
    assert response["requires_review"] is False


@pytest.mark.asyncio
async def test_update_declarative_artifact_reprojects_review_markers_and_disables_streaming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_id = "77777777-8888-9999-aaaa-bbbbbbbbbbbb"
    spec = _spec(
        id=artifact_id,
        name="custom_artifact",
        actions={"sent": "sent_at"},
        requires_review=True,
        review_resolves_on=("sent",),
        created_by_user_id="auth0|user",
        render_spec=_custom_render_spec(),
        example_content=_custom_example_content(),
        updated_at=_CATALOG_UPDATED_AT,
    )
    reprojection_calls: list[str] = []
    updates: list[dict] = []

    class _FakeDB:
        async def update_db_artifact(
            self,
            row_id: str,
            artifact_type: str,
            projector_factory,
            **artifact_updates,
        ):
            updates.append(artifact_updates)
            projection = projector_factory(
                {
                    "label": "Renamed",
                    "requires_review": spec.requires_review,
                    "review_resolves_on": spec.review_resolves_on,
                    "summarizer_name": spec.summarizer_name,
                    "updated_at": spec.updated_at,
                }
            )
            assert callable(projection.projector)
            reprojection_calls.append(artifact_type)
            return {"id": row_id}

        async def get_agent_names_by_artifact(self, ids: list[str]) -> dict[str, list[str]]:
            return {row_id: [] for row_id in ids}

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_database():
        return _FakeDB()

    async def _get_artifact(_db, _id_or_name: str, *, include_unavailable: bool = False) -> Artifact:
        assert include_unavailable is True
        return spec

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setattr(artifact_types_endpoint, "_invalidate_artifact_catalog_caches", lambda _tenant: None)
    await artifact_types_endpoint.update_artifact_type(
        artifact_types_endpoint.ArtifactTypeUpdateRequest(label="Renamed"),
        id_or_name="custom_artifact",
        current_user=SimpleNamespace(tenant_name="tenant-a"),
    )

    assert reprojection_calls == ["custom_artifact"]
    assert updates[0]["supports_streaming"] is False


@pytest.mark.asyncio
async def test_delete_artifact_type_uses_catalog_delete_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact_id = "77777777-8888-9999-aaaa-bbbbbbbbbbbb"
    deleted_ids: list[str] = []
    invalidated_tenants: list[str] = []

    class _FakeDB:
        async def delete_db_artifact_with_review_resolution(
            self,
            row_id: str,
            artifact_type: str,
        ) -> bool:
            deleted_ids.append(row_id)
            assert artifact_type == "custom_artifact"
            return True

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_database():
        return _FakeDB()

    async def _get_artifact(_db, _id_or_name: str, *, include_unavailable: bool = False) -> Artifact:
        assert include_unavailable is True
        return _spec(
            id=artifact_id,
            name="custom_artifact",
            created_by_user_id="auth0|user",
            render_spec=_custom_render_spec(),
            example_content=_custom_example_content(),
        )

    runtime_invalidation = AsyncMock()
    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setattr(artifact_types_endpoint, "_invalidate_artifact_catalog_caches", invalidated_tenants.append)
    monkeypatch.setattr(artifact_types_endpoint, "invalidate_tenant_runtime_caches", runtime_invalidation)
    response = await artifact_types_endpoint.delete_artifact_type(
        id_or_name="custom_artifact",
        current_user=SimpleNamespace(tenant_name="tenant-a"),
    )

    assert deleted_ids == [artifact_id]
    assert invalidated_tenants == ["tenant-a"]
    # Deleting a type mass-deactivates agent_artifacts rows, so every cached
    # agent tree in the tenant must be rebuilt.
    runtime_invalidation.assert_awaited_once_with(tools=False, operation="artifact type deletion")
    assert response.message == "Artifact type 'custom_artifact' deleted."


@pytest.mark.asyncio
async def test_delete_artifact_type_raises_when_catalog_delete_misses(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact_id = "77777777-8888-9999-aaaa-bbbbbbbbbbbb"

    class _FakeDB:
        async def delete_db_artifact_with_review_resolution(
            self,
            _row_id: str,
            _artifact_type: str,
        ) -> bool:
            return False

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_database():
        return _FakeDB()

    async def _get_artifact(_db, _id_or_name: str, *, include_unavailable: bool = False) -> Artifact:
        assert include_unavailable is True
        return _spec(id=artifact_id, name="custom_artifact", created_by_user_id="auth0|user")

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setattr(
        artifact_types_endpoint,
        "_invalidate_artifact_catalog_caches",
        lambda _tenant: pytest.fail("cache invalidation should not run after missed delete"),
    )

    with pytest.raises(HTTPException) as exc:
        await artifact_types_endpoint.delete_artifact_type(
            id_or_name="custom_artifact",
            current_user=SimpleNamespace(tenant_name="tenant-a"),
        )

    assert exc.value.status_code == 404
    assert "not found" in exc.value.detail


@pytest.mark.asyncio
async def test_create_artifact_type_rejects_internal_name(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _require_artifact_type_write(_current_user) -> None:
        return None

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(
        artifact_types_endpoint,
        "get_database",
        AsyncMock(side_effect=AssertionError("reserved names must be rejected before database access")),
    )

    with pytest.raises(HTTPException) as exc:
        await artifact_types_endpoint.create_artifact_type(
            artifact_types_endpoint.ArtifactTypeCreateRequest(
                name="approval_request",
                description="Approval request",
                label="Approval request",
            ),
            current_user=SimpleNamespace(user_id="auth0|user"),
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == "Artifact type 'approval_request' is reserved for internal use."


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

    async def _get_artifact(_db, _id_or_name: str, *, include_unavailable: bool = False):
        assert include_unavailable is True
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
            current_user=SimpleNamespace(user_id="auth0|user"),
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

    async def _get_artifact(_db, _id_or_name: str, *, include_unavailable: bool = False):
        assert include_unavailable is True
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
            current_user=SimpleNamespace(user_id="auth0|user"),
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("available", [False, True])
async def test_create_artifact_type_uses_requested_availability_and_starts_unassigned(
    monkeypatch: pytest.MonkeyPatch,
    available: bool,
) -> None:
    artifact_id = "cccccccc-dddd-eeee-ffff-000000000000"
    create_calls: list[dict[str, object]] = []

    class _FakeDB:
        async def create_db_artifact(self, **kwargs):
            create_calls.append(kwargs)
            return {"id": artifact_id}

        async def get_agent_names_by_artifact(self, ids: list[str]) -> dict[str, list[str]]:
            return {row_id: [] for row_id in ids}

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_database():
        return _FakeDB()

    async def _get_artifact(_db, id_or_name: str, *, include_unavailable: bool = False):
        assert include_unavailable is True
        if id_or_name == "custom_artifact":
            return None
        assert id_or_name == artifact_id
        return _spec(
            id=artifact_id,
            name="custom_artifact",
            available=available,
            created_by_user_id="auth0|user",
        )

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setattr(artifact_types_endpoint, "_invalidate_artifact_catalog_caches", lambda _tenant: None)

    response = await artifact_types_endpoint.create_artifact_type(
        artifact_types_endpoint.ArtifactTypeCreateRequest(
            name="custom_artifact",
            description="Custom artifact",
            label="Custom artifact",
            available=available,
        ),
        current_user=SimpleNamespace(user_id="auth0|user", tenant_name="tenant-a"),
    )

    assert create_calls
    assert create_calls[0]["name"] == "custom_artifact"
    assert create_calls[0]["available"] is available
    assert response["agents"] == []
    assert response["available"] is available
    assert response["origin"] == "user"


@pytest.mark.asyncio
async def test_create_artifact_type_from_draft_authorizes_and_returns_saved_catalog_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_id = "97e80b87-8bbb-47b2-b3b0-a6cf604f5bf1"
    access_calls: list[tuple[str, str, str]] = []
    finalize_calls: list[tuple[str, str]] = []

    class _FakeDB:
        async def get_artifact(self, draft_id: str):
            assert draft_id == "draft-1"
            return SimpleNamespace(
                artifact_type="draft_artifact_renderer",
                conversation_id="conversation-1",
            )

        async def get_agent_names_by_artifact(self, ids: list[str]) -> dict[str, list[str]]:
            return {row_id: [] for row_id in ids}

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_database():
        return _FakeDB()

    async def _get_artifact(_db, id_or_name: str, *, include_unavailable: bool = False):
        assert include_unavailable is True
        assert id_or_name == artifact_id
        return _spec(
            id=artifact_id,
            name="custom_artifact_97e80b878bbb47b2b3b0a6cf604f5bf1",
            created_by_user_id="auth0|user",
            render_spec=_custom_render_spec(),
            example_content=_custom_example_content(),
        )

    async def _require_conversation_access(
        conversation_id: str,
        user_id: str,
        *,
        required_access_level: str,
    ) -> None:
        access_calls.append((conversation_id, user_id, required_access_level))

    async def _finalize_custom_artifact_draft(draft_id: str, *, user_id: str):
        finalize_calls.append((draft_id, user_id))
        return artifact_id

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setattr(artifact_types_endpoint, "require_conversation_access", _require_conversation_access)
    monkeypatch.setattr(
        artifact_types_endpoint,
        "finalize_custom_artifact_draft",
        _finalize_custom_artifact_draft,
    )
    monkeypatch.setattr(artifact_types_endpoint, "_invalidate_artifact_catalog_caches", lambda _tenant: None)

    response = await artifact_types_endpoint.create_artifact_type_from_draft(
        draft_id="draft-1",
        current_user=SimpleNamespace(user_id="auth0|user", tenant_name="tenant-a"),
    )

    assert access_calls == [("conversation-1", "auth0|user", "editor")]
    assert finalize_calls == [("draft-1", "auth0|user")]
    assert response["id"] == artifact_id
    assert response["agents"] == []


@pytest.mark.asyncio
async def test_attach_artifact_rejects_globally_unavailable_type(monkeypatch: pytest.MonkeyPatch) -> None:
    disabled = _spec(
        id="99999999-aaaa-bbbb-cccc-dddddddddddd",
        name="disabled_artifact",
        available=False,
    )

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_agent_by_id(_id: str):
        return SimpleNamespace(_db_agent_id="agent-db-id")

    async def _get_database():
        return SimpleNamespace()

    async def _get_artifact(_db, _id_or_name: str, *, include_unavailable: bool = False) -> Artifact:
        assert include_unavailable is True
        return disabled

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)

    with pytest.raises(HTTPException) as exc:
        await artifact_types_endpoint.attach_artifact_to_agent(
            id="agent-1",
            artifact_id=disabled.id,
            current_user=SimpleNamespace(),
        )

    assert exc.value.status_code == 409
    assert "unavailable" in exc.value.detail


@pytest.mark.asyncio
async def test_attach_artifact_allows_assignment_to_main_agent(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(id="cccccccc-dddd-eeee-ffff-000000000000", name="custom_artifact")
    db = object()

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_agent_by_id(_id: str):
        return SimpleNamespace(name="MainAgent", _db_agent_id="agent-main-id")

    async def _get_database():
        return db

    async def _get_artifact(_db, _id_or_name: str, *, include_unavailable: bool = False) -> Artifact:
        assert _id_or_name == "custom_artifact"
        assert include_unavailable is True
        return spec

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    transaction = AsyncMock()
    monkeypatch.setattr(shared_endpoint, "attach_agent_resource_with_required_tools_in_transaction", transaction)
    runtime_cache = AsyncMock()
    monkeypatch.setattr(shared_endpoint, "invalidate_agent_resource_runtime_cache", runtime_cache)
    monkeypatch.setattr(artifact_types_endpoint, "_invalidate_artifact_catalog_caches", lambda _tenant: None)

    response = await artifact_types_endpoint.attach_artifact_to_agent(
        id="agent-main-id",
        artifact_id="custom_artifact",
        current_user=SimpleNamespace(tenant_name="tenant-a"),
    )

    transaction.assert_awaited_once_with(
        db,
        "agent-main-id",
        resource_type="artifact",
        resource_id=spec.id,
    )
    runtime_cache.assert_awaited_once_with(
        "agent-main-id",
        tools=True,
        operation="artifact attachment",
    )
    assert response.message == "Artifact type 'custom_artifact' attached to agent 'agent-main-id'"


@pytest.mark.asyncio
async def test_attach_artifact_409_leaves_assignment_unpersisted(monkeypatch: pytest.MonkeyPatch) -> None:
    spec = _spec(id="cccccccc-dddd-eeee-ffff-000000000000", name="custom_artifact")
    db = object()

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_agent_by_id(_id: str):
        return SimpleNamespace(name="OtherAgent", _db_agent_id="agent-other-id")

    async def _get_database():
        return db

    async def _get_artifact(_db, _id_or_name: str, *, include_unavailable: bool = False) -> Artifact:
        assert include_unavailable is True
        return spec

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setattr(
        shared_endpoint,
        "attach_agent_resource_with_required_tools_in_transaction",
        AsyncMock(side_effect=ValueError("Required tools are missing or inactive: load_artifact_spec")),
    )
    monkeypatch.setattr(
        artifact_types_endpoint,
        "_invalidate_artifact_catalog_caches",
        lambda _tenant: pytest.fail("nothing changed, catalog caches must stay untouched"),
    )

    with pytest.raises(HTTPException) as exc:
        await artifact_types_endpoint.attach_artifact_to_agent(
            id="agent-other-id",
            artifact_id="custom_artifact",
            current_user=SimpleNamespace(tenant_name="tenant-a"),
        )

    assert exc.value.status_code == 409
    assert "Required tools are missing or inactive" in exc.value.detail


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

    async def _get_artifact(_db, _id_or_name: str, *, include_unavailable: bool = False) -> Artifact:
        assert _id_or_name == "custom_artifact"
        assert include_unavailable is True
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
