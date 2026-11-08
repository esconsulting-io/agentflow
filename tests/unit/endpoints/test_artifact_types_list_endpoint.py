"""Tests for ``GET /artifact-types`` — the catalog list payload.

The catalog keeps agent bindings for assignment consumers even though the
Artifact settings table no longer renders them. Names must arrive sorted,
with an empty list for unbound types.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

from fastapi import FastAPI, HTTPException, Request
from httpx import ASGITransport, AsyncClient
from pydantic import ValidationError
import pytest
from sqlalchemy.exc import IntegrityError

from app.endpoints import (
    artifact_types as artifact_types_endpoint,
    artifacts as artifacts_endpoint,
    shared as shared_endpoint,
)
from config import settings as config_settings
from framework.artifacts import Artifact, specs as artifact_specs
from framework.artifacts.defaults import (
    artifact_id_for,
    default_artifact_ids_for_new_agents,
)
from framework.execution.runtime_partition import current_runtime_scope_partition
from framework.extensions import register_catalog_exposure_policy
from framework.extensions.contributions import extension_contribution_registry
from framework.plugins.contracts import ScopeOption, ScopePath, ScopeRef
from framework.services.resource_dependencies import resource_dependencies
from framework.services.runtime_scope_policy_snapshot_service import canonical_scope_partition
from tests.fixtures.principals import authenticated_principal_fixture

pytestmark = [pytest.mark.unit, pytest.mark.fast]

_CATALOG_UPDATED_AT = datetime(2026, 1, 1, tzinfo=timezone.utc)


@asynccontextmanager
async def _catalog_session():
    yield object()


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
    mdx_source: str | None = None,
    example_data: dict | None = None,
    is_active: bool = True,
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
        mdx_source=mdx_source,
        example_data=example_data,
        available=available,
        is_active=is_active,
        created_by_user_id=created_by_user_id,
        updated_at=updated_at,
    )


def _custom_mdx_source() -> str:
    return (
        "@surface account-snapshot catalog=basic\n\n"
        "@root\n"
        '<Column id="root">\n'
        '  <Text id="renewal_value">{{/renewal_value}}</Text>\n'
        "</Column>"
    )


def _custom_example_data() -> dict:
    return {"renewal_value": 240000}


@pytest.fixture(autouse=True)
def _code_dependency_graph(monkeypatch: pytest.MonkeyPatch) -> None:
    """These handlers run against stub databases, so the skill-row edges are the code graph alone."""

    async def _read_skill_dependency_graph(_session):
        return resource_dependencies()

    monkeypatch.setattr(artifact_types_endpoint, "read_skill_dependency_graph", _read_skill_dependency_graph)


def _patch_db(monkeypatch: pytest.MonkeyPatch, agents: dict[str, list[str]]) -> None:
    """Replace ``get_database()`` with a stub whose ``get_agent_names_by_artifact``
    returns the supplied mapping (empty list for ids not present)."""

    class _FakeDB:
        async_session_factory = staticmethod(_catalog_session)

        async def get_agent_names_by_artifact(self, ids: list[str], session=None) -> dict[str, list[str]]:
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

    async def _list_artifacts(
        *, db, include_unavailable: bool = False, session=None, include_body=None, include_archived=None
    ) -> list[Artifact]:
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
    expected_names = ("html_canvas", "report", "spreadsheet")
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
def test_artifact_type_availability_update_rejects_non_boolean_values(available: object) -> None:
    with pytest.raises(ValidationError):
        artifact_types_endpoint.ArtifactTypeAvailabilityUpdate(available=available)


def test_artifact_type_requests_reject_names_that_are_not_xml_tags() -> None:
    with pytest.raises(ValidationError):
        artifact_types_endpoint.ArtifactTypeCreateRequest(
            name="2026_summary",
            description="Summarize the year.",
            label="2026 summary",
        )


def test_direct_mdx_definition_requires_paired_valid_fields() -> None:
    with pytest.raises(HTTPException, match="must be provided together"):
        artifact_types_endpoint._validate_mdx_definition(
            mdx_source=_custom_mdx_source(),
            example_data=None,
        )

    definition = artifact_types_endpoint._validate_mdx_definition(
        mdx_source=_custom_mdx_source(),
        example_data=_custom_example_data(),
    )
    assert definition.mdx.catalog_id == "basic"


def test_direct_mdx_create_rejects_catalog_managed_options() -> None:
    request = artifact_types_endpoint.ArtifactTypeCreateRequest(
        name="renewal_brief",
        description="Summarize a renewal.",
        label="Renewal brief",
        mdx_source=_custom_mdx_source(),
        example_data=_custom_example_data(),
        supports_streaming=True,
    )

    with pytest.raises(HTTPException, match="catalog-managed"):
        artifact_types_endpoint._reject_incompatible_mdx_create_fields(request)


def test_artifact_type_catalog_exposes_archive_and_restore_but_no_delete() -> None:
    methods_by_path = {
        route.path: route.methods for route in artifact_types_endpoint.router.routes if hasattr(route, "methods")
    }

    assert methods_by_path["/artifact-types/{id_or_name}/archive"] == {"POST"}
    assert methods_by_path["/artifact-types/{id_or_name}/restore"] == {"POST"}
    assert "DELETE" not in methods_by_path["/artifact-types/{id_or_name}"]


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
            "render_spec": _custom_mdx_source(),
            "example_content": _custom_example_data(),
        }
        if request_type == "create"
        else {
            "render_spec": _custom_mdx_source(),
            "example_content": _custom_example_data(),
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

    async def _get_artifact(
        _db,
        _id_or_name: str,
        *,
        include_unavailable: bool = False,
    ) -> Artifact:
        assert include_unavailable is True
        return _spec(
            id="77777777-8888-9999-aaaa-bbbbbbbbbbbb",
            name="custom_artifact",
            created_by_user_id="auth0|user",
            mdx_source=_custom_mdx_source(),
            example_data=_custom_example_data(),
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
    assert "allow only" in exc.value.detail


@pytest.mark.asyncio
async def test_runtime_type_specs_include_unavailable_artifacts(monkeypatch: pytest.MonkeyPatch) -> None:
    unavailable = _spec(id="44444444-5555-6666-7777-888888888888", name="custom_summary", available=False)

    async def _list_artifacts(
        *, db, include_unavailable: bool = False, include_archived: bool = False, session=None, include_body=None
    ) -> list[Artifact]:
        assert include_unavailable is True
        assert include_archived is True
        return [unavailable]

    async def _get_database():
        return object()

    monkeypatch.setattr(artifacts_endpoint, "_list_artifacts", _list_artifacts)
    monkeypatch.setattr(artifacts_endpoint, "get_database", _get_database)

    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy("test.history", hidden_artifacts={"custom_summary"})
        response = await artifacts_endpoint.list_artifact_types()
    finally:
        extension_contribution_registry.restore(snapshot)

    assert [item["name"] for item in response] == ["custom_summary"]


@pytest.mark.asyncio
async def test_runtime_type_specs_prefer_active_definition_for_reused_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archived = _spec(
        id="44444444-5555-6666-7777-888888888888",
        name="custom_summary",
        is_active=False,
        updated_at=datetime(2026, 1, 1, tzinfo=timezone.utc),
    )
    active = _spec(
        id="55555555-6666-7777-8888-999999999999",
        name="custom_summary",
        updated_at=datetime(2026, 2, 1, tzinfo=timezone.utc),
    )

    async def _list_artifacts(
        *,
        db,
        include_unavailable: bool = False,
        include_archived: bool = False,
    ) -> list[Artifact]:
        assert include_unavailable is True
        assert include_archived is True
        return [archived, active]

    monkeypatch.setattr(artifacts_endpoint, "_list_artifacts", _list_artifacts)
    monkeypatch.setattr(artifacts_endpoint, "get_database", AsyncMock(return_value=object()))

    response = await artifacts_endpoint.list_artifact_types()

    assert len(response) == 1
    assert response[0]["id"] == active.id
    assert response[0]["name"] == active.name


@pytest.mark.asyncio
async def test_configuration_artifact_catalog_filters_policy_hidden_types(monkeypatch: pytest.MonkeyPatch) -> None:
    visible = _spec(id="44444444-5555-6666-7777-888888888888", name="visible_summary")
    hidden = _spec(id="55555555-6666-7777-8888-999999999999", name="hidden_summary")

    async def _list_artifacts(
        *, db, include_unavailable: bool = False, session=None, include_body=None, include_archived=None
    ) -> list[Artifact]:
        assert include_unavailable is False
        return [visible, hidden]

    monkeypatch.setattr(artifact_types_endpoint, "list_artifacts", _list_artifacts)
    _patch_db(monkeypatch, {})
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy("test.catalog", hidden_artifacts={hidden.name})

        response = await artifact_types_endpoint.get_artifact_types()
    finally:
        extension_contribution_registry.restore(snapshot)

    assert [item["name"] for item in response] == [visible.name]


@pytest.mark.asyncio
async def test_artifact_schema_and_manifest_catalogs_filter_policy_hidden_types(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    schemas = {"visible_summary": {"type": "object"}, "hidden_summary": {"type": "object"}}
    manifests = [{"type": "visible_summary"}, {"type": "hidden_summary"}]
    monkeypatch.setattr(artifact_types_endpoint, "get_all_schemas", lambda: schemas)
    monkeypatch.setattr(artifact_types_endpoint, "artifact_manifests", lambda: manifests)
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy("test.catalog", hidden_artifacts={"hidden_summary"})

        filtered_schemas = await artifact_types_endpoint.get_artifact_type_schemas()
        filtered_manifests = await artifact_types_endpoint.get_artifact_type_manifests()
    finally:
        extension_contribution_registry.restore(snapshot)

    assert filtered_schemas == {"visible_summary": {"type": "object"}}
    assert filtered_manifests == [{"type": "visible_summary"}]


@pytest.mark.asyncio
async def test_list_endpoint_includes_code_registered_actions(monkeypatch: pytest.MonkeyPatch) -> None:
    event_only = _spec(id="44444444-5555-6666-7777-888888888888", name="event_fixture")
    backend_routed = _spec(
        id="55555555-6666-7777-8888-999999999999",
        name="podcast_episode",
    )

    async def _list_artifacts(
        *, db, include_unavailable: bool = False, session=None, include_body=None, include_archived=None
    ) -> list[Artifact]:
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

    async def _list_artifacts(
        *, db, include_unavailable: bool = False, session=None, include_body=None, include_archived=None
    ) -> list[Artifact]:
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
    async def _list_artifacts(
        *, db, include_unavailable: bool = False, session=None, include_body=None, include_archived=None
    ) -> list[Artifact]:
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
    assert response["required_tools"] == ["load_artifact_spec"]
    assert response["required_skills"] == []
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

    async def _list_artifacts(
        *, db, include_unavailable: bool = False, session=None, include_body=None, include_archived=None
    ) -> list[Artifact]:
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
async def test_list_endpoint_includes_unavailable_archived_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    archived = _spec(
        id="66666666-7777-8888-9999-aaaaaaaaaaaa",
        name="archived_artifact",
        available=False,
        is_active=False,
    )

    async def _require_artifact_type_admin(_current_user) -> None:
        return None

    async def _list_artifacts(
        *, db, include_unavailable: bool = False, include_archived: bool = False, session=None, include_body=None
    ) -> list[Artifact]:
        assert include_unavailable is True
        assert include_archived is True
        return [archived]

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_admin", _require_artifact_type_admin)
    monkeypatch.setattr(artifact_types_endpoint, "list_artifacts", _list_artifacts)
    _patch_db(monkeypatch, {})

    response = await artifact_types_endpoint.get_artifact_types(
        include_archived=True,
        current_user=SimpleNamespace(),
    )

    assert response[0]["name"] == "archived_artifact"


@pytest.mark.asyncio
async def test_detail_endpoint_includes_unavailable_archived_row(monkeypatch: pytest.MonkeyPatch) -> None:
    archived = _spec(
        id="66666666-7777-8888-9999-aaaaaaaaaaaa",
        name="archived_artifact",
        available=False,
        is_active=False,
    )

    async def _require_artifact_type_admin(_current_user) -> None:
        return None

    async def _get_artifact(
        _db,
        _id_or_name: str,
        *,
        include_unavailable: bool = False,
        include_archived: bool = False,
    ) -> Artifact:
        assert include_unavailable is True
        assert include_archived is True
        return archived

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_admin", _require_artifact_type_admin)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    _patch_db(monkeypatch, {})

    response = await artifact_types_endpoint.get_artifact_type_details(
        id_or_name="archived_artifact",
        include_archived=True,
        current_user=SimpleNamespace(),
    )

    assert response["name"] == "archived_artifact"


@pytest.mark.asyncio
async def test_update_artifact_type_availability_toggles_catalog_row(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact_id = "77777777-8888-9999-aaaa-bbbbbbbbbbbb"
    enabled_state = True
    set_calls: list[tuple[str, bool]] = []

    class _FakeDB:
        async_session_factory = staticmethod(_catalog_session)

        async def set_db_artifact_available(self, row_id: str, available: bool):
            nonlocal enabled_state
            set_calls.append((row_id, available))
            enabled_state = available
            return {"id": row_id, "available": available}

        async def get_agent_names_by_artifact(self, ids: list[str], session=None) -> dict[str, list[str]]:
            return {row_id: [] for row_id in ids}

    async def _get_database():
        return _FakeDB()

    async def _get_artifact(
        _db,
        _id_or_name: str,
        *,
        include_unavailable: bool = False,
    ) -> Artifact:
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
    runtime_invalidation.assert_awaited_once_with(tools=True, operation="artifact type availability update")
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
        async_session_factory = staticmethod(_catalog_session)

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

        async def get_agent_names_by_artifact(self, ids: list[str], session=None) -> dict[str, list[str]]:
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
        mdx_source=(
            "@surface custom catalog=basic\n\n"
            "@root\n"
            '<Column id="root">\n'
            '  <Text id="health">{{/health}}</Text>\n'
            "</Column>"
        ),
        example_data={"health": "healthy"},
        updated_at=_CATALOG_UPDATED_AT,
    )
    reprojection_calls: list[str] = []
    updates: list[dict] = []

    class _FakeDB:
        async_session_factory = staticmethod(_catalog_session)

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

        async def get_agent_names_by_artifact(self, ids: list[str], session=None) -> dict[str, list[str]]:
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
async def test_update_legacy_artifact_metadata_rebuilds_teaching_body(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact_id = "77777777-8888-9999-aaaa-bbbbbbbbbbbb"
    render_spec = {
        "version": 1,
        "sections": [
            {
                "key": "summary",
                "title": "Summary",
                "fields": [{"key": "title", "label": "Title", "kind": "text"}],
            }
        ],
    }
    spec = _spec(
        id=artifact_id,
        name="custom_artifact",
        created_by_user_id="auth0|user",
        render_spec=render_spec,
        example_content={"title": "Renewal"},
    )
    updates: list[dict] = []

    class _FakeDB:
        async_session_factory = staticmethod(_catalog_session)

        async def update_db_artifact(self, _row_id: str, _artifact_type: str, _projector_factory, **artifact_updates):
            updates.append(artifact_updates)
            return {"id": artifact_id}

        async def get_agent_names_by_artifact(self, ids: list[str], session=None) -> dict[str, list[str]]:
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

    assert updates[0]["body"].startswith("# Renamed\n")
    assert "custom_artifact description" in updates[0]["body"]
    assert "`title` (string): Title" in updates[0]["body"]
    assert updates[0]["supports_streaming"] is False


@pytest.mark.asyncio
async def test_archive_artifact_type_invalidates_catalog_runtime(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact_id = "77777777-8888-9999-aaaa-bbbbbbbbbbbb"
    archived: list[tuple[str, str]] = []
    invalidated_tenants: list[str] = []

    class _FakeDB:
        async def archive_db_artifact(self, row_id: str, artifact_type: str) -> bool:
            archived.append((row_id, artifact_type))
            return True

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_database():
        return _FakeDB()

    async def _get_artifact(
        _db,
        _id_or_name: str,
        *,
        include_unavailable: bool = False,
        include_archived: bool = False,
    ) -> Artifact:
        assert include_unavailable is True
        assert include_archived is True
        return _spec(
            id=artifact_id,
            name="custom_artifact",
            created_by_user_id="auth0|user",
            mdx_source=_custom_mdx_source(),
            example_data=_custom_example_data(),
        )

    runtime_invalidation = AsyncMock()
    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setattr(artifact_types_endpoint, "_invalidate_artifact_catalog_caches", invalidated_tenants.append)
    monkeypatch.setattr(artifact_types_endpoint, "invalidate_tenant_runtime_caches", runtime_invalidation)
    response = await artifact_types_endpoint.archive_artifact_type(
        id_or_name="custom_artifact",
        current_user=SimpleNamespace(tenant_name="tenant-a"),
    )

    assert archived == [(artifact_id, "custom_artifact")]
    assert invalidated_tenants == ["tenant-a"]
    # Catalog lifecycle also converges implicit tools; expire executable caches
    # while retaining resource assignments for restoration.
    runtime_invalidation.assert_awaited_once_with(tools=True, operation="artifact type archival")
    assert response.message == "Artifact type 'custom_artifact' archived."


@pytest.mark.asyncio
async def test_archive_artifact_type_is_idempotent_for_an_archived_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archived_row = _spec(
        id="77777777-8888-9999-aaaa-bbbbbbbbbbbb",
        name="custom_artifact",
        created_by_user_id="auth0|user",
        is_active=False,
    )

    class _FakeDB:
        async def archive_db_artifact(self, _row_id: str, _artifact_type: str) -> bool:
            pytest.fail("an already archived row must not be archived again")

    async def _get_database():
        return _FakeDB()

    async def _get_artifact(
        _db,
        _id_or_name: str,
        *,
        include_unavailable: bool = False,
        include_archived: bool = False,
    ) -> Artifact:
        assert include_unavailable is True
        assert include_archived is True
        return archived_row

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", AsyncMock(return_value=None))
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)

    response = await artifact_types_endpoint.archive_artifact_type(
        id_or_name="custom_artifact",
        current_user=SimpleNamespace(tenant_name="tenant-a"),
    )

    assert response.message == "Artifact type 'custom_artifact' archived."


@pytest.mark.asyncio
async def test_archive_artifact_type_raises_when_catalog_archive_misses(monkeypatch: pytest.MonkeyPatch) -> None:
    artifact_id = "77777777-8888-9999-aaaa-bbbbbbbbbbbb"

    class _FakeDB:
        async def archive_db_artifact(self, _row_id: str, _artifact_type: str) -> bool:
            return False

    async def _require_artifact_type_write(_current_user) -> None:
        return None

    async def _get_database():
        return _FakeDB()

    async def _get_artifact(
        _db,
        _id_or_name: str,
        *,
        include_unavailable: bool = False,
        include_archived: bool = False,
    ) -> Artifact:
        assert include_unavailable is True
        assert include_archived is True
        return _spec(id=artifact_id, name="custom_artifact", created_by_user_id="auth0|user")

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", _require_artifact_type_write)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setattr(
        artifact_types_endpoint,
        "_invalidate_artifact_catalog_caches",
        lambda _tenant: pytest.fail("cache invalidation should not run after missed archive"),
    )

    with pytest.raises(HTTPException) as exc:
        await artifact_types_endpoint.archive_artifact_type(
            id_or_name="custom_artifact",
            current_user=SimpleNamespace(tenant_name="tenant-a"),
        )

    assert exc.value.status_code == 404
    assert "not found" in exc.value.detail


@pytest.mark.asyncio
async def test_restore_artifact_type_reactivates_definition_with_assignments_intact(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_id = "77777777-8888-9999-aaaa-bbbbbbbbbbbb"
    restored_ids: list[str] = []

    class _FakeDB:
        async def restore_db_artifact(self, row_id: str) -> dict:
            restored_ids.append(row_id)
            return {"id": row_id}

    async def _get_database():
        return _FakeDB()

    async def _get_artifact(
        _db,
        _id_or_name: str,
        *,
        include_unavailable: bool = False,
        include_archived: bool = False,
    ) -> Artifact:
        assert include_unavailable is True
        assert include_archived is True
        return _spec(
            id=artifact_id,
            name="custom_artifact",
            created_by_user_id="auth0|user",
            is_active=False,
        )

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", AsyncMock(return_value=None))
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setattr(artifact_types_endpoint, "_invalidate_artifact_catalog_caches", lambda _tenant: None)
    runtime_invalidation = AsyncMock()
    monkeypatch.setattr(artifact_types_endpoint, "invalidate_tenant_runtime_caches", runtime_invalidation)

    response = await artifact_types_endpoint.restore_artifact_type(
        id_or_name="custom_artifact",
        current_user=SimpleNamespace(tenant_name="tenant-a"),
    )

    assert restored_ids == [artifact_id]
    assert response.message == "Artifact type 'custom_artifact' restored."
    runtime_invalidation.assert_awaited_once_with(tools=True, operation="artifact type restoration")


@pytest.mark.asyncio
async def test_restore_artifact_type_conflicts_when_name_has_been_reused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class _FakeDB:
        async def restore_db_artifact(self, _row_id: str) -> dict:
            raise IntegrityError("UPDATE", {}, SimpleNamespace(sqlstate="23505"))

    async def _get_artifact(
        _db,
        _id_or_name: str,
        *,
        include_unavailable: bool = False,
        include_archived: bool = False,
    ) -> Artifact:
        assert include_unavailable is True
        assert include_archived is True
        return _spec(
            id="77777777-8888-9999-aaaa-bbbbbbbbbbbb",
            name="custom_artifact",
            created_by_user_id="auth0|user",
            is_active=False,
        )

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", AsyncMock(return_value=None))
    monkeypatch.setattr(artifact_types_endpoint, "get_database", AsyncMock(return_value=_FakeDB()))
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)

    with pytest.raises(HTTPException) as exc:
        await artifact_types_endpoint.restore_artifact_type(
            id_or_name="77777777-8888-9999-aaaa-bbbbbbbbbbbb",
            current_user=SimpleNamespace(tenant_name="tenant-a"),
        )

    assert exc.value.status_code == 409
    assert (
        exc.value.detail
        == "Artifact type 'custom_artifact' cannot be restored while another active type uses that name."
    )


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
async def test_create_artifact_type_returns_conflict_for_concurrent_active_name_creation(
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
                body="Emit <custom_artifact>...</custom_artifact>.",
            ),
            current_user=SimpleNamespace(user_id="auth0|user"),
        )

    assert exc.value.status_code == 409
    assert exc.value.detail == "Artifact type 'custom_artifact' already exists."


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
                body="Emit <custom_artifact>...</custom_artifact>.",
            ),
            current_user=SimpleNamespace(user_id="auth0|user"),
        )


@pytest.mark.asyncio
async def test_create_artifact_type_defaults_available_and_starts_unassigned(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    artifact_id = "cccccccc-dddd-eeee-ffff-000000000000"
    create_calls: list[dict[str, object]] = []

    class _FakeDB:
        async_session_factory = staticmethod(_catalog_session)

        async def create_db_artifact(self, **kwargs):
            create_calls.append(kwargs)
            return {"id": artifact_id}

        async def get_agent_names_by_artifact(self, ids: list[str], session=None) -> dict[str, list[str]]:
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
            body="Emit <custom_artifact>...</custom_artifact>.",
        ),
        current_user=SimpleNamespace(user_id="auth0|user", tenant_name="tenant-a"),
    )

    assert create_calls
    assert create_calls[0]["name"] == "custom_artifact"
    assert create_calls[0]["available"] is True
    assert response["agents"] == []
    assert response["available"] is True
    assert response["origin"] == "user"


@pytest.mark.asyncio
@pytest.mark.parametrize("correct_details", [False, True])
@pytest.mark.parametrize("scoped", [False, True])
async def test_create_artifact_type_from_draft_authorizes_and_returns_saved_catalog_row(
    monkeypatch: pytest.MonkeyPatch,
    correct_details: bool,
    scoped: bool,
) -> None:
    artifact_id = "97e80b87-8bbb-47b2-b3b0-a6cf604f5bf1"
    access_calls: list[tuple[str, str, str]] = []
    finalize_calls: list[tuple[str, str]] = []
    principal = authenticated_principal_fixture(user_id="auth0|user", tenant_name="tenant-a")
    expected_path = (ScopeRef(provider="external", scope_type="hq", scope_id="verified-hq"),) if scoped else ()
    previous_partition = current_runtime_scope_partition()
    monkeypatch.setattr(config_settings, "RUNTIME_SCOPE_PARTITIONING_ENABLED", True)
    expected_partition = (
        canonical_scope_partition(
            "tenant-a",
            [{"provider": ref.provider, "scopeType": ref.scope_type, "scopeId": ref.scope_id} for ref in expected_path],
        )
        if scoped
        else previous_partition
    )

    async def resolve_scope(*_args, **_kwargs):
        return "external", ScopePath(
            segments=tuple(ScopeOption(ref=ref, display_name="Verified HQ") for ref in expected_path)
        )

    monkeypatch.setattr(artifact_types_endpoint, "resolve_admin_scope_selection", resolve_scope)

    class _FakeDB:
        async_session_factory = staticmethod(_catalog_session)

        async def get_artifact(self, draft_id: str):
            assert draft_id == "draft-1"
            return SimpleNamespace(
                artifact_type="draft_artifact_renderer",
                conversation_id="conversation-1",
            )

        async def get_agent_names_by_artifact(self, ids: list[str], session=None) -> dict[str, list[str]]:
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
            mdx_source=_custom_mdx_source(),
            example_data=_custom_example_data(),
        )

    async def _require_conversation_access(
        conversation_id: str,
        user_id: str,
        *,
        required_access_level: str,
    ) -> None:
        assert current_runtime_scope_partition() == expected_partition
        access_calls.append((conversation_id, user_id, required_access_level))

    context = (
        artifact_types_endpoint.CustomArtifactAuthoringContext(label="Release", description="Release overview.")
        if correct_details
        else None
    )

    async def _finalize_custom_artifact_draft(
        draft_id: str, *, user_id: str, authoring_context, creation_scope_path=()
    ):
        assert authoring_context == context
        assert creation_scope_path == expected_path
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
        current_user=principal,
        http_request=Request(
            {"type": "http", "headers": [(b"x-agentflow-scope-id", b"untrusted-input")] if scoped else []}
        ),
        authoring_context=context,
    )

    assert access_calls == [("conversation-1", principal.user_id, "editor")]
    assert finalize_calls == [("draft-1", principal.user_id)]
    assert current_runtime_scope_partition() == previous_partition
    assert response["id"] == artifact_id
    assert response["agents"] == []
    assert response["mdx_source"] == _custom_mdx_source()
    assert response["example_data"] == _custom_example_data()
    assert response["render_spec"] is None
    assert response["example_content"] is None


@pytest.mark.asyncio
async def test_from_draft_returns_reviewable_details_for_invalid_authoring_context(monkeypatch) -> None:
    context = {"label": "Release", "description": "x" * 1025}

    async def allow(*_args, **_kwargs):
        return None

    async def get_draft(_draft_id):
        return SimpleNamespace(artifact_type="draft_artifact_renderer", conversation_id="conversation-1")

    async def get_db():
        return SimpleNamespace(get_artifact=get_draft)

    async def finalize(*_args, **_kwargs):
        raise artifact_types_endpoint.CustomArtifactDraftAuthoringDetailsError(context)

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", allow)
    monkeypatch.setattr(artifact_types_endpoint, "require_conversation_access", allow)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", get_db)
    monkeypatch.setattr(artifact_types_endpoint, "finalize_custom_artifact_draft", finalize)
    with pytest.raises(HTTPException) as exc:
        await artifact_types_endpoint.create_artifact_type_from_draft(
            draft_id="draft-1",
            current_user=authenticated_principal_fixture(user_id="auth0|user", tenant_name="tenant-a"),
            http_request=Request({"type": "http", "headers": []}),
        )
    assert exc.value.status_code == 409
    assert exc.value.detail == {
        "code": "artifact_authoring_details_invalid",
        "message": "Review the artifact name and description before saving.",
        "authoring_context": context,
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("runtime", [False, True], ids=["denied-selected-scope", "runtime-cannot-save"])
async def test_draft_save_denies_unverified_scope_or_runtime_admin_before_any_write(monkeypatch, runtime):
    from app.endpoints import catalog_scope
    from app.middleware.auth0_middleware import get_current_user

    principal = authenticated_principal_fixture(
        user_id="draft-denied-user",
        tenant_name="draft-denied-tenant",
        token_scopes=("agentflow:admin",),
        token_use="runtime_session" if runtime else None,
    )

    async def current_user():
        return principal

    async def deny_selection(*_args, **_kwargs):
        raise HTTPException(status_code=403, detail="Artifact creation scope is invalid or no longer authorized.")

    database = AsyncMock(side_effect=AssertionError("Denied authoring must not access draft storage"))
    finalize = AsyncMock(side_effect=AssertionError("Denied authoring must not finalize a draft"))
    monkeypatch.setattr(artifact_types_endpoint, "resolve_admin_scope_selection", deny_selection)
    monkeypatch.setattr(catalog_scope, "resolve_verified_scope_selection", deny_selection)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", database)
    monkeypatch.setattr(artifact_types_endpoint, "finalize_custom_artifact_draft", finalize)
    app = FastAPI()
    app.include_router(artifact_types_endpoint.router, prefix="/api/v1")
    app.dependency_overrides[get_current_user] = current_user
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.post(
            "/api/v1/artifact-types/from-draft/denied-draft", headers={"x-agentflow-scope-id": "denied"}
        )
    assert response.status_code == 403
    expected = (
        "Tenant admin permission required for artifact type changes."
        if runtime
        else "Artifact creation scope is invalid or no longer authorized."
    )
    assert response.json() == {"detail": expected}
    database.assert_not_awaited()
    finalize.assert_not_awaited()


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
    monkeypatch.setattr(artifact_types_endpoint, "get_active_agent_catalog_entry", _get_agent_by_id)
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
async def test_attach_artifact_rejects_policy_hidden_type_before_assignment(monkeypatch: pytest.MonkeyPatch) -> None:
    hidden = _spec(id="99999999-aaaa-bbbb-cccc-dddddddddddd", name="hidden_artifact")
    transaction = AsyncMock()

    async def _get_agent_by_id(_id: str):
        return SimpleNamespace(_db_agent_id="agent-db-id")

    async def _get_database():
        return object()

    async def _get_artifact(_db, _id_or_name: str, *, include_unavailable: bool = False) -> Artifact:
        return hidden

    monkeypatch.setattr(artifact_types_endpoint, "_require_artifact_type_write", AsyncMock(return_value=None))
    monkeypatch.setattr(artifact_types_endpoint, "get_agent_by_id", _get_agent_by_id)
    monkeypatch.setattr(artifact_types_endpoint, "get_active_agent_catalog_entry", _get_agent_by_id)
    monkeypatch.setattr(artifact_types_endpoint, "get_database", _get_database)
    monkeypatch.setattr(artifact_types_endpoint, "get_artifact", _get_artifact)
    monkeypatch.setattr(shared_endpoint, "attach_agent_resource_with_required_tools_in_transaction", transaction)
    snapshot = extension_contribution_registry.snapshot()
    try:
        register_catalog_exposure_policy("test.catalog", hidden_artifacts={hidden.name})

        with pytest.raises(HTTPException) as exc:
            await artifact_types_endpoint.attach_artifact_to_agent(
                id="agent-1",
                artifact_id=hidden.id,
                current_user=SimpleNamespace(),
            )
    finally:
        extension_contribution_registry.restore(snapshot)

    assert exc.value.status_code == 404
    transaction.assert_not_awaited()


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
    monkeypatch.setattr(artifact_types_endpoint, "get_active_agent_catalog_entry", _get_agent_by_id)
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
    monkeypatch.setattr(artifact_types_endpoint, "get_active_agent_catalog_entry", _get_agent_by_id)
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
    monkeypatch.setattr(artifact_types_endpoint, "get_active_agent_catalog_entry", _get_agent_by_id)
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
