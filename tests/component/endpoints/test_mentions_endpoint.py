"""HTTP contract tests for mention badge hydration routes."""

from __future__ import annotations

from collections import Counter
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from app.endpoints import mention_types, request_context
from framework.bootstrap.catalog_readiness import TenantCatalogNotReady
from framework.context.tool_context import get_tenant_id, get_user_id
from framework.mentions import providers as mention_providers
from framework.mentions.models import (
    MentionDefinition,
    MentionHydrationResult,
    MentionOptionHover,
    MentionOptionHoverField,
)
from framework.mentions.providers import MentionSearchProvider
from framework.models.agent_models import AgentConfig
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.core, pytest.mark.unit]


def _build_test_app():
    app = FastAPI()
    app.include_router(mention_types.router, prefix="/api/v1")
    app.dependency_overrides[mention_types.get_current_user] = _test_user
    return app


def _test_user():
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|mention-user"),
        email="mention-user@example.com",
        tenant_name="tenant-a",
        name="Mention User",
    )


class _Provider(MentionSearchProvider):
    key = "account"
    label = "Accounts"
    description = ""

    async def hydrate(self, definition, *, ref_id, ref=None):
        _ = (definition, ref)
        return MentionHydrationResult(id="provider-account-1", name="Acme")

    async def hover(self, definition, *, ref_id):
        _ = (definition, ref_id)
        return MentionOptionHover(fields=[MentionOptionHoverField(label="Owner", value="Ada")])


class _Db:
    pass


def _definition() -> MentionDefinition:
    return MentionDefinition(
        id="system:account",
        key="account",
        label="Account",
        provider_key="account",
        icon="building",
        icon_color="blue",
        drawer_config={"kind": "record", "record_type": "account"},
    )


def test_resolve_route_awaits_request_context_and_returns_hydrated_badge():
    user = _test_user()

    async def _get_database():
        return _Db()

    async def _list_mention_types(_db, *, enabled_only=False):
        assert enabled_only is False
        return [_definition()]

    client = TestClient(_build_test_app())
    with (
        patch.object(mention_types, "get_database", _get_database),
        patch.object(mention_types, "list_mention_types", _list_mention_types),
        patch.object(mention_types, "get_provider", return_value=_Provider()),
        patch.object(request_context, "resolve_request_tool_context_admin", new=AsyncMock(return_value=True)) as admin,
    ):
        response = client.post(
            "/api/v1/mentions/resolve",
            headers={"Authorization": "Bearer mention-token"},
            json={"refs": [{"type": "account", "id": "account-1"}]},
        )

    assert response.status_code == 200
    assert response.json() == {
        "results": [
            {
                "type": "account",
                "id": "account-1",
                "status": "resolved",
                "name": "Acme",
                "icon": "building",
                "icon_color": "blue",
                "drawer": {
                    "kind": "record",
                    "record_type": "account",
                    "panel": None,
                    "url_template": None,
                    "auto_preview": None,
                    "history_limit": None,
                },
            }
        ]
    }
    admin.assert_awaited_once_with(user)


def test_hover_route_awaits_request_context_and_returns_live_fields():
    user = _test_user()

    async def _get_database():
        return _Db()

    async def _get_mention_type(_db, id_or_key):
        assert id_or_key == "account"
        return _definition()

    client = TestClient(_build_test_app())
    with (
        patch.object(mention_types, "get_database", _get_database),
        patch.object(mention_types, "get_mention_type", _get_mention_type),
        patch.object(mention_types, "get_provider", return_value=_Provider()),
        patch.object(request_context, "resolve_request_tool_context_admin", new=AsyncMock(return_value=True)) as admin,
    ):
        response = client.post(
            "/api/v1/mentions/hover",
            headers={"Authorization": "Bearer mention-token"},
            json={"type": "account", "id": "account-1"},
        )

    assert response.status_code == 200
    assert response.json() == {"fields": [{"label": "Owner", "value": "Ada"}]}
    admin.assert_awaited_once_with(user)


@pytest.fixture(autouse=True)
def catalog_ready(monkeypatch):
    """The fake database has no readiness row; the gate's outcome is set per test."""
    gate = AsyncMock()
    monkeypatch.setattr(mention_types, "require_catalog_ready", gate)
    return gate


class _SearchDb:
    def __init__(self, catalog_size=1):
        self.reads = Counter()
        self.rows = [
            {
                "id": str(uuid4()),
                "key": f"choice_{index}",
                "label": f"Choice {index}",
                "description": "",
                "trigger": "@",
                "icon": "keyword-tag",
                "icon_color": "gray",
                "provider_key": "static",
                "source_config": {"options": [{"id": "ada", "name": "Ada Smith"}]},
                "display_config": {},
                "drawer_config": {},
                "hover_config": {},
                "enrichment_config": {},
                "created_by_user_id": _test_user().user_id,
            }
            for index in range(catalog_size)
        ]
        self.agent = AgentConfig(
            id=str(uuid4()), name="Mention Agent", metadata={"mention_type_keys": [self.rows[0]["key"]]}
        )
        self.availability = {}
        self.session_leases = 0
        self.unleased_reads = Counter()

    @asynccontextmanager
    async def async_session_factory(self):
        self.session_leases += 1
        yield object()

    def _count(self, name, session):
        self.reads[name] += 1
        if session is None:
            self.unleased_reads[name] += 1

    async def get_agent(self, agent_id, *, session=None):
        self._count("agent", session)
        return self.agent if self.agent is not None and self.agent.id == agent_id else None

    async def get_db_mention_type(self, *, id=None, key=None):
        self.reads["definition"] += 1
        return next((row for row in self.rows if row["id"] == id or row["key"] == key), None)

    async def list_db_mention_types(self, *, session=None):
        self._count("catalog", session)
        return self.rows

    async def list_db_mention_type_availability(self, *, session=None):
        self._count("availability_list", session)
        return self.availability

    async def get_db_mention_type_availability(self, mention_type_key):
        self.reads["availability"] += 1
        return self.availability.get(mention_type_key)


@pytest.mark.parametrize("catalog_size", [1, 50])
@pytest.mark.parametrize("endpoint", ["search", "manifest"])
def test_agent_mentions_load_without_unrelated_runtime_setup(catalog_size, endpoint):
    db = _SearchDb(catalog_size)
    agent_id = db.agent.id
    definition = db.rows[0]
    path = (
        f"/api/v1/agents/{agent_id}/mentions/{definition['id']}/search?q=ada&limit=6"
        if endpoint == "search"
        else f"/api/v1/agents/{agent_id}/mentions/manifest"
    )
    with (
        patch.object(mention_types, "get_database", new=AsyncMock(return_value=db)),
        patch.object(
            mention_types,
            "get_agent_by_id",
            new=AsyncMock(side_effect=HTTPException(status_code=503, detail="Unrelated runtime unavailable")),
            create=True,
        ),
        patch.object(request_context, "resolve_request_tool_context_admin", new=AsyncMock(return_value=False)),
    ):
        response = TestClient(_build_test_app()).get(path)

    assert response.status_code == 200
    if endpoint == "search":
        assert [(item["id"], item["name"]) for item in response.json()] == [("ada", "Ada Smith")]
        assert db.reads == {"agent": 1, "definition": 1, "availability": 1, "catalog": 1, "availability_list": 1}
    else:
        assert response.json()["agent_id"] == agent_id
        assert [item["key"] for item in response.json()["mention_types"]] == [definition["key"]]
        assert db.reads == {"agent": 1, "catalog": 1, "availability_list": 1}
        assert db.session_leases == 1
        assert db.unleased_reads == {}


@pytest.mark.parametrize("endpoint", ["search", "manifest"])
@pytest.mark.parametrize("state", ["missing", "inactive"])
def test_agent_mentions_reject_unavailable_agents(endpoint, state):
    db = _SearchDb()
    agent_id = db.agent.id
    if state == "missing":
        db.agent = None
    else:
        db.agent.is_active = False
    path = f"/api/v1/agents/{agent_id}/mentions/"
    path += f"{db.rows[0]['id']}/search?q=ada" if endpoint == "search" else "manifest"
    with (
        patch.object(mention_types, "get_database", new=AsyncMock(return_value=db)),
        patch.object(request_context, "resolve_request_tool_context_admin", new=AsyncMock(return_value=False)),
    ):
        response = TestClient(_build_test_app()).get(path)
    assert response.status_code == 404
    assert response.json() == {"detail": f"Agent with ID '{agent_id}' not found"}
    assert db.reads == {"agent": 1}


@pytest.mark.parametrize("endpoint", ["search", "manifest"])
def test_agent_mentions_require_a_ready_catalog_before_reading_the_agent(endpoint, catalog_ready):
    db = _SearchDb()
    catalog_ready.side_effect = TenantCatalogNotReady()
    path = f"/api/v1/agents/{db.agent.id}/mentions/"
    path += f"{db.rows[0]['id']}/search?q=ada" if endpoint == "search" else "manifest"
    with (
        patch.object(mention_types, "get_database", new=AsyncMock(return_value=db)),
        patch.object(request_context, "resolve_request_tool_context_admin", new=AsyncMock(return_value=False)),
        pytest.raises(TenantCatalogNotReady),
    ):
        TestClient(_build_test_app()).get(path)
    catalog_ready.assert_awaited_once()
    assert db.reads == {}
    assert db.session_leases == 1


def test_agent_mention_search_observes_assignment_and_enablement_changes():
    db = _SearchDb(2)
    agent_id = db.agent.id
    row = db.rows[0]
    path = f"/api/v1/agents/{agent_id}/mentions/{row['id']}/search?q=ada"
    with (
        patch.object(mention_types, "get_database", new=AsyncMock(return_value=db)),
        patch.object(request_context, "resolve_request_tool_context_admin", new=AsyncMock(return_value=False)),
    ):
        client = TestClient(_build_test_app())
        assert client.get(path).status_code == 200
        db.agent.metadata = {"mention_type_keys": [db.rows[1]["key"]]}
        response = client.get(path)
        assert response.status_code == 404
        assert response.json() == {"detail": f"Mention type '{row['id']}' not found for agent '{agent_id}'."}
        db.agent.metadata = {"mention_type_keys": [row["key"]]}
        db.availability[row["key"]] = False
        response = client.get(path)
        assert response.status_code == 404
        assert response.json() == {"detail": f"Mention type '{row['id']}' not found."}


def test_agent_mention_search_ignores_unrelated_mention_integration_failure(monkeypatch):
    db = _SearchDb(2)
    db.agent.metadata = {"mention_type_keys": [row["key"] for row in db.rows]}
    db.rows[1]["provider_key"] = "unrelated"
    provider = _Provider()
    provider.key = "unrelated"
    provider.integration_id = "unrelated"
    monkeypatch.setitem(mention_providers._PROVIDERS, "unrelated", provider)

    async def unavailable_provider(provider):
        if provider.key == "unrelated":
            raise HTTPException(status_code=503, detail="Unrelated integration unavailable")
        return None

    monkeypatch.setattr(mention_providers, "_mention_provider_unavailable_reason", unavailable_provider)
    with (
        patch.object(mention_types, "get_database", new=AsyncMock(return_value=db)),
        patch.object(request_context, "resolve_request_tool_context_admin", new=AsyncMock(return_value=False)),
    ):
        response = TestClient(_build_test_app()).get(
            f"/api/v1/agents/{db.agent.id}/mentions/{db.rows[0]['id']}/search?q=ada"
        )
    assert response.status_code == 200
    assert [(item["id"], item["name"]) for item in response.json()] == [("ada", "Ada Smith")]


@pytest.mark.parametrize("endpoint", ["search", "manifest"])
@pytest.mark.parametrize("available", [True, False])
def test_agent_mentions_enforce_requested_provider_availability_in_user_context(monkeypatch, endpoint, available):
    db = _SearchDb()
    row = db.rows[0]
    provider = mention_providers.get_provider("static")
    monkeypatch.setattr(provider, "integration_id", "requested")

    async def availability_in_user_context(_provider):
        assert get_tenant_id() == _test_user().tenant_name
        assert get_user_id() == _test_user().user_id
        return None if available else "Requested integration unavailable"

    monkeypatch.setattr(mention_providers, "_mention_provider_unavailable_reason", availability_in_user_context)
    path = f"/api/v1/agents/{db.agent.id}/mentions/"
    path += f"{row['id']}/search?q=ada" if endpoint == "search" else "manifest"
    with (
        patch.object(mention_types, "get_database", new=AsyncMock(return_value=db)),
        patch.object(request_context, "resolve_request_tool_context_admin", new=AsyncMock(return_value=False)),
    ):
        response = TestClient(_build_test_app()).get(path)
    if endpoint == "manifest":
        assert response.status_code == 200
        assert [item["key"] for item in response.json()["mention_types"]] == ([row["key"]] if available else [])
    elif available:
        assert response.status_code == 200
        assert [(item["id"], item["name"]) for item in response.json()] == [("ada", "Ada Smith")]
    else:
        assert response.status_code == 404
        assert response.json() == {"detail": f"Mention type '{row['id']}' not found for agent '{db.agent.id}'."}
