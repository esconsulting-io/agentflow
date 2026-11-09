"""HTTP contract tests for mention badge hydration routes."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import mention_types, request_context
from framework.mentions.models import (
    MentionDefinition,
    MentionHydrationResult,
    MentionOptionHover,
    MentionOptionHoverField,
)
from framework.mentions.providers import MentionSearchProvider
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

    async def _list_mention_types(_db, *, include_unavailable):
        assert include_unavailable is True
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
