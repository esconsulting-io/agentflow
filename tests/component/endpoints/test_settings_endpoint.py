"""Tests for the /settings endpoint surface."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import settings as settings_endpoint
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.core, pytest.mark.unit]


def _build_test_app(current_user_dependency):
    app = FastAPI()
    app.include_router(settings_endpoint.router)
    app.dependency_overrides[settings_endpoint.get_current_user] = current_user_dependency
    return app


def _test_user() -> AuthenticatedPrincipal:
    return authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|user_test"),
        email="test@example.com",
        tenant_name="tenant-a",
        name="Test User",
    )


def test_get_settings_returns_merged_settings():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    merged = {
        "personalization": {
            "voice": "friendly",
            "style": "balanced",
            "verbosity": "low",
            "aboutUser": "",
            "customInstructions": "",
        },
        "model": {"subAgentModel": "openai/gpt-5.4-mini"},
    }
    mock_svc = AsyncMock()
    mock_svc.get_settings = AsyncMock(return_value=merged)

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.get("/settings")

    assert response.status_code == 200
    body = response.json()
    assert body["settings"] == merged
    assert body["user_id"] == canonical_test_user_id("auth0|user_test")
    assert "auth0_user_id" not in body
    assert body["tenant_name"] == "tenant-a"


def test_get_settings_propagates_service_error_as_500():
    app = _build_test_app(_test_user)
    client = TestClient(app, raise_server_exceptions=False)

    mock_svc = AsyncMock()
    mock_svc.get_settings = AsyncMock(side_effect=RuntimeError("settings backend unavailable"))

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.get("/settings")

    assert response.status_code == 500


def test_update_settings_accepts_supported_model_settings():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    merged = {"model": {"subAgentModel": "openai/gpt-5.4-mini"}}
    mock_svc = AsyncMock()
    mock_svc.update_user_settings = AsyncMock(return_value=merged)

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch(
            "/settings",
            json={"settings": {"model": {"subAgentModel": "openai/gpt-5.4-mini"}}},
        )

    assert response.status_code == 200
    assert response.json()["settings"] == merged
    mock_svc.update_user_settings.assert_awaited_once()
    assert mock_svc.update_user_settings.await_args.kwargs["settings"] == {
        "model": {"subAgentModel": "openai/gpt-5.4-mini"}
    }


def test_update_settings_rejects_whitespace_repaired_model_settings():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    mock_svc = AsyncMock()

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch(
            "/settings",
            json={"settings": {"model": {"subAgentModel": " openai/gpt-5.4-mini "}}},
        )

    assert response.status_code == 422
    assert "leading or trailing whitespace" in response.text
    mock_svc.update_user_settings.assert_not_awaited()


def test_update_settings_rejects_unsupported_model_settings():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    mock_svc = AsyncMock()

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch("/settings", json={"settings": {"model": {"subAgentModel": "gpt-4.1"}}})

    assert response.status_code == 422
    assert "Unsupported settings.model.subAgentModel" in response.text
    mock_svc.update_user_settings.assert_not_called()


def test_update_settings_rejects_null_required_model_settings():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    mock_svc = AsyncMock()

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch("/settings", json={"settings": {"model": {"selectedModel": None}}})

    assert response.status_code == 422
    assert "settings.model.selectedModel is required" in response.text
    mock_svc.update_user_settings.assert_not_called()


def test_update_settings_allows_null_nullable_model_settings():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    merged = {"model": {"pinnedDefaultModel": None, "subAgentModel": None}}
    mock_svc = AsyncMock()
    mock_svc.update_user_settings = AsyncMock(return_value=merged)

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch(
            "/settings",
            json={"settings": {"model": {"pinnedDefaultModel": None, "subAgentModel": None}}},
        )

    assert response.status_code == 200
    assert mock_svc.update_user_settings.await_args.kwargs["settings"] == {
        "model": {"pinnedDefaultModel": None, "subAgentModel": None}
    }


def test_update_settings_accepts_exact_tool_settings():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    merged = {
        "tools": {
            "selectedTools": ["calculator"],
            "hasExplicitToolSelection": True,
        }
    }
    mock_svc = AsyncMock()
    mock_svc.update_user_settings = AsyncMock(return_value=merged)

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch(
            "/settings",
            json={
                "settings": {
                    "tools": {
                        "selectedTools": ["calculator"],
                        "hasExplicitToolSelection": True,
                    }
                }
            },
        )

    assert response.status_code == 200
    assert mock_svc.update_user_settings.await_args.kwargs["settings"] == merged


def test_update_settings_rejects_tool_settings_without_intent_flag():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    mock_svc = AsyncMock()

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch(
            "/settings",
            json={"settings": {"tools": {"selectedTools": ["calculator"]}}},
        )

    assert response.status_code == 422
    assert "settings.tools.hasExplicitToolSelection is required" in response.text
    mock_svc.update_user_settings.assert_not_called()


def test_update_settings_validates_personalization_settings():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    merged = {"personalization": {"voice": "friendly", "style": "balanced", "verbosity": "low"}}
    mock_svc = AsyncMock()
    mock_svc.update_user_settings = AsyncMock(return_value=merged)

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch(
            "/settings",
            json={"settings": {"personalization": {"voice": "friendly", "style": "balanced", "verbosity": "low"}}},
        )

    assert response.status_code == 200
    assert mock_svc.update_user_settings.await_args.kwargs["settings"] == {
        "personalization": {"voice": "friendly", "style": "balanced", "verbosity": "low"}
    }


def test_update_settings_rejects_invalid_personalization_settings():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    mock_svc = AsyncMock()

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch("/settings", json={"settings": {"personalization": {"verbosity": "LOW"}}})

    assert response.status_code == 422
    assert "settings.personalization.verbosity must be one of" in response.text
    mock_svc.update_user_settings.assert_not_called()


def test_update_settings_rejects_legacy_personalization_keys():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    mock_svc = AsyncMock()

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch("/settings", json={"settings": {"personalization": {"baseStyleTone": "friendly"}}})

    assert response.status_code == 422
    assert "Unsupported personalization setting" in response.text
    mock_svc.update_user_settings.assert_not_called()
