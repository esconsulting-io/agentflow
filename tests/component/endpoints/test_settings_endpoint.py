"""Tests for the /settings endpoint surface."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from app.endpoints import settings as settings_endpoint
from app.middleware.auth0_middleware import AuthenticatedPrincipal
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
    settings = mock_svc.update_user_settings.await_args.kwargs["settings"]
    assert isinstance(settings, settings_endpoint.SettingsPatch)
    return settings.to_update_dict()


def _complete_settings(overrides: dict) -> dict:
    return SettingsService._complete_settings(overrides)


def test_get_settings_returns_merged_settings():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    merged = _complete_settings(
        {
            "personalization": {"aboutUser": "Operations lead"},
            "model": {"subAgentModel": "openai/gpt-5.4-mini"},
        }
    )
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


def test_get_settings_rejects_partial_internal_response_contract():
    app = _build_test_app(_test_user)
    client = TestClient(app, raise_server_exceptions=False)
    mock_svc = AsyncMock()
    mock_svc.get_settings = AsyncMock(return_value={"general": {"showReasoning": True}})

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


def test_update_settings_accepts_supported_model_settings():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    merged = _complete_settings({"model": {"subAgentModel": "openai/gpt-5.4-mini"}})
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
    assert _settings_patch_passed_to_service(mock_svc) == {"model": {"subAgentModel": "openai/gpt-5.4-mini"}}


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
    [error] = response.json()["detail"]
    assert error["loc"] == ["body", "settings", "model", "subAgentModel"]
    assert "Unsupported model" in error["msg"]
    mock_svc.update_user_settings.assert_not_called()


def test_update_settings_rejects_null_required_model_settings():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    mock_svc = AsyncMock()

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch("/settings", json={"settings": {"model": {"selectedModel": None}}})

    assert response.status_code == 422
    [error] = response.json()["detail"]
    assert error["loc"] == ["body", "settings", "model", "selectedModel"]
    assert error["msg"].startswith("Value error, model is required")
    mock_svc.update_user_settings.assert_not_called()


def test_update_settings_allows_null_nullable_model_settings():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    merged = _complete_settings(
        {"model": {"pinnedDefaultModel": None, "subAgentModel": None, "selectedChatAgentId": None}}
    )
    mock_svc = AsyncMock()
    mock_svc.update_user_settings = AsyncMock(return_value=merged)

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch(
            "/settings",
            json={
                "settings": {
                    "model": {
                        "pinnedDefaultModel": None,
                        "subAgentModel": None,
                        "selectedChatAgentId": None,
                    }
                }
            },
        )

    assert response.status_code == 200
    assert _settings_patch_passed_to_service(mock_svc) == {
        "model": {"pinnedDefaultModel": None, "subAgentModel": None, "selectedChatAgentId": None}
    }


def test_update_settings_rejects_removed_tool_settings():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    mock_svc = AsyncMock()

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch(
            "/settings",
            json={"settings": {"tools": {"selectedTools": ["calculator"]}}},
        )

    assert response.status_code == 422
    assert "settings.tools is no longer supported" in response.text
    mock_svc.update_user_settings.assert_not_called()


def test_update_settings_validates_personalization_settings():
    app = _build_test_app(_test_user)
    client = TestClient(app)

    merged = _complete_settings({"personalization": {"aboutUser": "CSM leader"}})
    mock_svc = AsyncMock()
    mock_svc.update_user_settings = AsyncMock(return_value=merged)

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch(
            "/settings",
            json={"settings": {"personalization": {"aboutUser": " CSM leader "}}},
        )

    assert response.status_code == 200
    assert _settings_patch_passed_to_service(mock_svc) == {"personalization": {"aboutUser": "CSM leader"}}


def test_update_settings_rejects_agent_owned_personalization_keys():
    """Response shaping is agent-owned; the user-settings PATCH rejects the
    removed keys loudly instead of silently dropping them."""
    app = _build_test_app(_test_user)
    client = TestClient(app)

    mock_svc = AsyncMock()

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        for removed_key in ("voice", "style", "verbosity", "customInstructions"):
            response = client.patch("/settings", json={"settings": {"personalization": {removed_key: "anything"}}})
            assert response.status_code == 422
            assert "configured per agent" in response.text
        non_string = client.patch("/settings", json={"settings": {"personalization": {"aboutUser": 42}}})

    assert non_string.status_code == 422
    assert "settings.personalization.aboutUser must be a string" in non_string.text
    mock_svc.update_user_settings.assert_not_awaited()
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


@pytest.mark.parametrize(
    ("settings_patch", "expected_patch"),
    [
        (
            {
                "general": {
                    "streamingEnabled": False,
                    "verboseEnabled": False,
                    "showReasoning": False,
                    "reasoningEffort": "medium",
                    "reasoningSummary": "concise",
                    "followUpEnabled": False,
                    "titleRegenerationInterval": 1,
                }
            },
            {
                "general": {
                    "streamingEnabled": False,
                    "verboseEnabled": False,
                    "showReasoning": False,
                    "reasoningEffort": "medium",
                    "reasoningSummary": "concise",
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
            {
                "capabilities": {
                    "enableReflection": True,
                    "archivalAutoRecall": True,
                    "conversationAutoRecall": True,
                }
            },
            {
                "capabilities": {
                    "enableReflection": True,
                    "archivalAutoRecall": True,
                    "conversationAutoRecall": True,
                }
            },
        ),
        (
            {
                "generation": {
                    "maxTokensOverride": 4096,
                    "topPOverride": 1,
                    "frequencyPenaltyOverride": -2,
                    "presencePenaltyOverride": 2,
                }
            },
            {
                "generation": {
                    "maxTokensOverride": 4096,
                    "topPOverride": 1.0,
                    "frequencyPenaltyOverride": -2.0,
                    "presencePenaltyOverride": 2.0,
                }
            },
        ),
        (
            {
                "model": {
                    "selectedModel": "openai/gpt-5.4",
                    "pinnedDefaultModel": None,
                    "backgroundModel": "openai/gpt-5.4-mini",
                    "subAgentModel": None,
                    "subAgentReasoningEffort": "high",
                    "selectedChatAgentId": SELECTED_CHAT_AGENT_ID,
                }
            },
            {
                "model": {
                    "selectedModel": "openai/gpt-5.4",
                    "pinnedDefaultModel": None,
                    "backgroundModel": "openai/gpt-5.4-mini",
                    "subAgentModel": None,
                    "subAgentReasoningEffort": "high",
                    "selectedChatAgentId": SELECTED_CHAT_AGENT_ID,
                }
            },
        ),
        (
            {"autocomplete": {"enabled": True, "triggerThreshold": 1, "debounceDelay": 0}},
            {"autocomplete": {"enabled": True, "triggerThreshold": 1, "debounceDelay": 0}},
        ),
    ],
    ids=["general", "personalization", "appearance", "capabilities", "generation", "model", "autocomplete"],
)
def test_update_settings_accepts_valid_partial_patch_for_every_section(settings_patch, expected_patch):
    app = _build_test_app(_test_user)
    client = TestClient(app)
    mock_svc = AsyncMock()
    mock_svc.update_user_settings = AsyncMock(return_value=_complete_settings(expected_patch))

    with patch.object(settings_endpoint, "get_settings_service", new=AsyncMock(return_value=mock_svc)):
        response = client.patch("/settings", json={"settings": settings_patch})

    assert response.status_code == 200
    assert _settings_patch_passed_to_service(mock_svc) == expected_patch


@pytest.mark.parametrize(
    ("section", "unknown_field"),
    [
        ("general", "auditProbe"),
        ("personalization", "baseStyleTone"),
        ("appearance", "backgroundImage"),
        ("capabilities", "archiveEverything"),
        ("generation", "temperatureOverride"),
        ("model", "selected_model"),
        ("autocomplete", "maxSuggestions"),
    ],
)
def test_update_settings_rejects_unknown_field_in_every_section_without_calling_service(section, unknown_field):
    app = _build_test_app(_test_user)
    client = TestClient(app)
    get_service = AsyncMock()

    with patch.object(settings_endpoint, "get_settings_service", new=get_service):
        response = client.patch("/settings", json={"settings": {section: {unknown_field: True}}})

    assert response.status_code == 422
    assert unknown_field in response.text
    get_service.assert_not_awaited()


@pytest.mark.parametrize(
    "section",
    ["general", "personalization", "appearance", "capabilities", "generation", "model", "autocomplete"],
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
        {"general": {"reasoningEffort": "extreme"}},
        {"general": {"reasoningSummary": "full"}},
        {"general": {"titleRegenerationInterval": 0}},
        {"personalization": {"aboutUser": 42}},
        {"appearance": {"chatBackgroundCss": False}},
        {"capabilities": {"enableReflection": "true"}},
        {"generation": {"maxTokensOverride": 0}},
        {"generation": {"topPOverride": 1.1}},
        {"generation": {"frequencyPenaltyOverride": -2.1}},
        {"generation": {"presencePenaltyOverride": 2.1}},
        {"model": {"selectedModel": None}},
        {"model": {"backgroundModel": "gpt-4.1"}},
        {"model": {"subAgentReasoningEffort": "extreme"}},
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


def test_settings_patch_openapi_schema_is_strict_and_uses_canonical_wire_keys():
    app = _build_test_app(_test_user)
    schemas = app.openapi()["components"]["schemas"]
    request_schema = schemas["SettingsUpdateRequest"]
    settings_ref = request_schema["properties"]["settings"]["$ref"]
    settings_schema = schemas[settings_ref.rsplit("/", 1)[-1]]

    assert request_schema["additionalProperties"] is False
    assert settings_schema["additionalProperties"] is False
    assert set(settings_schema["properties"]) == {
        "general",
        "personalization",
        "appearance",
        "capabilities",
        "generation",
        "model",
        "autocomplete",
    }
    assert "tools" not in settings_schema["properties"]

    section_properties = {
        "general": {
            "streamingEnabled",
            "verboseEnabled",
            "showReasoning",
            "reasoningEffort",
            "reasoningSummary",
            "followUpEnabled",
            "titleRegenerationInterval",
        },
        "personalization": {"aboutUser"},
        "appearance": {"chatBackgroundCss"},
        "capabilities": {
            "memoryEnabled",
            "enableReflection",
            "archivalAutoRecall",
            "conversationAutoRecall",
        },
        "generation": {
            "maxTokensOverride",
            "topPOverride",
            "frequencyPenaltyOverride",
            "presencePenaltyOverride",
        },
        "model": {
            "selectedModel",
            "pinnedDefaultModel",
            "backgroundModel",
            "subAgentModel",
            "subAgentReasoningEffort",
            "selectedChatAgentId",
        },
        "autocomplete": {"enabled", "triggerThreshold", "debounceDelay"},
    }
    for section_name, expected_fields in section_properties.items():
        section_ref = settings_schema["properties"][section_name]["$ref"]
        section_schema = schemas[section_ref.rsplit("/", 1)[-1]]
        assert section_schema["additionalProperties"] is False
        assert set(section_schema["properties"]) == expected_fields

    model_ref = settings_schema["properties"]["model"]["$ref"]
    model_schema = schemas[model_ref.rsplit("/", 1)[-1]]
    for field_name in ("pinnedDefaultModel", "subAgentModel", "selectedChatAgentId"):
        field_schema = model_schema["properties"][field_name]
        assert "enum" not in field_schema
        assert {"type": "null"} in field_schema["anyOf"]

    selected_agent_string_schema = next(
        option
        for option in model_schema["properties"]["selectedChatAgentId"]["anyOf"]
        if option.get("type") == "string"
    )
    assert selected_agent_string_schema["minLength"] == 1
    assert selected_agent_string_schema["maxLength"] == 255

    response_schema = schemas["SettingsResponse"]
    assert set(response_schema["required"]) == {"settings", "user_id", "tenant_name"}
    response_settings_ref = response_schema["properties"]["settings"]["$ref"]
    response_settings_schema = schemas[response_settings_ref.rsplit("/", 1)[-1]]
    assert response_settings_schema["additionalProperties"] is False
    assert set(response_settings_schema["required"]) == set(section_properties)
    for section_name, expected_fields in section_properties.items():
        section_ref = response_settings_schema["properties"][section_name]["$ref"]
        section_schema = schemas[section_ref.rsplit("/", 1)[-1]]
        assert section_schema["additionalProperties"] is False
        assert set(section_schema["required"]) == expected_fields
