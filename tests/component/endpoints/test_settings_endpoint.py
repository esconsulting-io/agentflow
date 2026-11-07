"""Tests for the /settings endpoint surface."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import settings as settings_endpoint
from app.middleware.auth0_middleware import AuthenticatedPrincipal
from framework.extensions import AgentFlowExtension, ExtensionRegistry
from framework.extensions.registry import LoadedExtension
from framework.services.settings_service import SettingsService
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.core, pytest.mark.unit]

SELECTED_CHAT_AGENT_ID = str(uuid4())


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


def _settings_patch_passed_to_service(mock_svc: AsyncMock) -> dict:
    settings = mock_svc.update_settings.await_args.kwargs["settings"]
    assert isinstance(settings, settings_endpoint.SettingsPatch)
    return settings.to_update_dict()


def _complete_settings(overrides: dict) -> dict:
    return SettingsService._complete_settings(overrides)


@pytest.mark.parametrize("shared", [False, True])
def test_get_settings_returns_merged_settings(monkeypatch, shared):
    registry = ExtensionRegistry()
    registry.register(
        LoadedExtension(
            "test", AgentFlowExtension(id="test", version="1.0.0", register=lambda: None, tenant_chat_settings=shared)
        )
    )
    monkeypatch.setattr(settings_endpoint, "extension_registry", registry)
    app = _build_test_app(_test_user)
    client = TestClient(app)

    merged = _complete_settings(
        {
            "personalization": {"aboutUser": "Operations lead"},
            "model": {"selectedChatAgentId": SELECTED_CHAT_AGENT_ID},
        }
    )
    mock_svc = AsyncMock()
    mock_svc.get_settings = AsyncMock(return_value=merged)
    mock_svc.capture_client_timezone = MagicMock(return_value=None)

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.get("/settings", params={"client_timezone": "America/New_York"})

    assert response.status_code == 200
    mock_svc.capture_client_timezone.assert_called_once_with(
        canonical_test_user_id("auth0|user_test"),
        client_timezone="America/New_York",
        user_settings=merged,
    )
    body = response.json()
    assert body["settings"] == merged
    assert body["user_id"] == (None if shared else canonical_test_user_id("auth0|user_test"))
    assert "auth0_user_id" not in body
    assert body["tenant_name"] == "tenant-a"


@pytest.mark.parametrize("operation", ["patch", "reset"])
@pytest.mark.parametrize("admin", [False, True])
def test_shared_settings_mutations_require_signed_admin_authority(monkeypatch, operation, admin):
    registry = ExtensionRegistry()
    registry.register(
        LoadedExtension(
            "test", AgentFlowExtension(id="test", version="1.0.0", register=lambda: None, tenant_chat_settings=True)
        )
    )
    monkeypatch.setattr(settings_endpoint, "extension_registry", registry)
    principal = _test_user().model_copy(update={"token_scopes": ("agentflow:admin",) if admin else ()})
    client = TestClient(_build_test_app(lambda: principal))
    service = AsyncMock()
    service.update_settings.return_value = _complete_settings({})
    service.reset_settings.return_value = _complete_settings({})
    load_service = AsyncMock(return_value=service)
    monkeypatch.setattr(settings_endpoint, "get_settings_service", load_service)
    response = (
        client.patch("/settings", json={"settings": {}}) if operation == "patch" else client.post("/settings/reset")
    )
    if not admin:
        assert response.status_code == 403
        assert response.json() == {"detail": "Tenant admin permission required for shared chat settings."}
        load_service.assert_not_awaited()
    else:
        assert response.status_code == 200
        assert response.json() == {"settings": _complete_settings({}), "user_id": None, "tenant_name": "tenant-a"}
        mutation = service.update_settings if operation == "patch" else service.reset_settings
        assert mutation.await_args.kwargs["is_tenant_admin"] is True
        assert mutation.await_args.kwargs["user_id"] == principal.user_id


def test_get_settings_rejects_partial_internal_response_contract():
    app = _build_test_app(_test_user)
    client = TestClient(app, raise_server_exceptions=False)
    mock_svc = AsyncMock()
    mock_svc.get_settings = AsyncMock(return_value={"general": {"showReasoning": True}})
    mock_svc.capture_client_timezone = MagicMock(return_value=None)

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.get("/settings")

    assert response.status_code == 500


def test_get_settings_propagates_service_error_as_500():
    app = _build_test_app(_test_user)
    client = TestClient(app, raise_server_exceptions=False)

    mock_svc = AsyncMock()
    mock_svc.get_settings = AsyncMock(side_effect=RuntimeError("settings backend unavailable"))

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.get("/settings")

    assert response.status_code == 500


def test_update_settings_allows_null_nullable_model_settings():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    merged = _complete_settings({"model": {"selectedChatAgentId": None}})
    mock_svc = AsyncMock()
    mock_svc.update_settings = AsyncMock(return_value=merged)

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch(
            "/settings",
            json={"settings": {"model": {"selectedChatAgentId": None}}},
        )

    assert response.status_code == 200
    assert _settings_patch_passed_to_service(mock_svc) == {"model": {"selectedChatAgentId": None}}


def test_update_settings_validates_personalization_settings():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    merged = _complete_settings({"personalization": {"aboutUser": "CSM leader"}})
    mock_svc = AsyncMock()
    mock_svc.update_settings = AsyncMock(return_value=merged)

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch(
            "/settings",
            json={"settings": {"personalization": {"aboutUser": " CSM leader "}}},
        )

    assert response.status_code == 200
    assert _settings_patch_passed_to_service(mock_svc) == {"personalization": {"aboutUser": "CSM leader"}}


@pytest.mark.parametrize(
    ("settings_patch", "expected_patch"),
    [
        (
            {
                "general": {
                    "streamingEnabled": False,
                    "verboseEnabled": False,
                    "showReasoning": False,
                    "followUpEnabled": False,
                    "titleRegenerationInterval": 1,
                }
            },
            {
                "general": {
                    "streamingEnabled": False,
                    "verboseEnabled": False,
                    "showReasoning": False,
                    "followUpEnabled": False,
                    "titleRegenerationInterval": 1,
                }
            },
        ),
        (
            {"personalization": {"aboutUser": "  Operations lead  "}},
            {"personalization": {"aboutUser": "Operations lead"}},
        ),
        (
            {"appearance": {"chatBackgroundCss": "linear-gradient(#fff, #eee)"}},
            {"appearance": {"chatBackgroundCss": "linear-gradient(#fff, #eee)"}},
        ),
        (
            {"capabilities": {"memoryEnabled": False}},
            {"capabilities": {"memoryEnabled": False}},
        ),
        (
            {
                "model": {
                    "selectedChatAgentId": SELECTED_CHAT_AGENT_ID,
                }
            },
            {
                "model": {
                    "selectedChatAgentId": SELECTED_CHAT_AGENT_ID,
                }
            },
        ),
        (
            {"autocomplete": {"enabled": True, "triggerThreshold": 1, "debounceDelay": 0}},
            {"autocomplete": {"enabled": True, "triggerThreshold": 1, "debounceDelay": 0}},
        ),
    ],
    ids=["general", "personalization", "appearance", "capabilities", "model", "autocomplete"],
)
def test_update_settings_accepts_valid_partial_patch_for_every_section(settings_patch, expected_patch):
    app = _build_test_app(_test_user)
    client = TestClient(app)
    mock_svc = AsyncMock()
    mock_svc.update_settings = AsyncMock(return_value=_complete_settings(expected_patch))

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch("/settings", json={"settings": settings_patch})

    assert response.status_code == 200
    assert _settings_patch_passed_to_service(mock_svc) == expected_patch


@pytest.mark.parametrize(
    "section",
    ["general", "personalization", "appearance", "capabilities", "model", "autocomplete"],
)
def test_update_settings_rejects_non_object_section_without_calling_service(section):
    app = _build_test_app(_test_user)
    client = TestClient(app)
    get_service = AsyncMock()

    with patch.object(settings_endpoint, "get_settings_service", new=get_service):
        response = client.patch("/settings", json={"settings": {section: "medium"}})

    assert response.status_code == 422
    assert f"settings.{section} must be an object" in response.text
    get_service.assert_not_awaited()


@pytest.mark.parametrize(
    "settings_patch",
    [
        {"general": {"streamingEnabled": 1}},
        {"general": {"titleRegenerationInterval": 0}},
        {"personalization": {"aboutUser": 42}},
        {"personalization": {"detectedTimezone": "America/New_York"}},
        {"appearance": {"chatBackgroundCss": False}},
        {"capabilities": {"memoryEnabled": "true"}},
        {"model": {"selectedChatAgentId": ""}},
        {"model": {"selectedChatAgentId": " padded-agent-id "}},
        {"model": {"selectedChatAgentId": "a" * 256}},
        {"autocomplete": {"enabled": 1}},
        {"autocomplete": {"triggerThreshold": 0}},
        {"autocomplete": {"debounceDelay": -1}},
    ],
)
def test_update_settings_rejects_invalid_values_without_calling_service(settings_patch):
    app = _build_test_app(_test_user)
    client = TestClient(app)
    get_service = AsyncMock()

    with patch.object(settings_endpoint, "get_settings_service", new=get_service):
        response = client.patch("/settings", json={"settings": settings_patch})

    assert response.status_code == 422
    get_service.assert_not_awaited()


def test_update_settings_rejects_unknown_top_level_section_and_outer_field():
    app = _build_test_app(_test_user)
    client = TestClient(app)
    get_service = AsyncMock()

    with patch.object(settings_endpoint, "get_settings_service", new=get_service):
        unknown_section = client.patch("/settings", json={"settings": {"auditProbe": {"enabled": True}}})
        unknown_outer = client.patch("/settings", json={"settings": {}, "dryRun": True})

    assert unknown_section.status_code == 422
    assert "auditProbe" in unknown_section.text
    assert unknown_outer.status_code == 422
    assert "dryRun" in unknown_outer.text
    get_service.assert_not_awaited()
