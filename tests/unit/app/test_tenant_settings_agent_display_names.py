from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

from fastapi import HTTPException
from pydantic import ValidationError
import pytest

from app.endpoints import tenant_settings
from tests.fixtures.principals import canonical_test_user_id

pytestmark = pytest.mark.unit

MAIN_AGENT_ID = str(uuid.uuid4())
RESEARCH_AGENT_ID = str(uuid.uuid4())
INACTIVE_AGENT_ID = str(uuid.uuid4())
ADMIN_USER_ID = canonical_test_user_id("auth0|admin")
EMPTY_CONFIG_SCHEMA = {
    "type": "object",
    "properties": {},
    "required": [],
    "additionalProperties": False,
}


@pytest.fixture(autouse=True)
def display_name_database(monkeypatch):
    @asynccontextmanager
    async def session_factory():
        yield object()

    async def database():
        return SimpleNamespace(async_session_factory=session_factory)

    monkeypatch.setattr(tenant_settings, "get_database", database)


class _FakeRegistry:
    def __init__(self) -> None:
        self.configs = [
            SimpleNamespace(id=MAIN_AGENT_ID, name="MainAgent", label="AI Agent"),
            SimpleNamespace(id=RESEARCH_AGENT_ID, name="ResearchAgent", label="Research"),
        ]

    async def list_active_agent_display_names(self, *, agent_id=None, session=None):
        return [config for config in self.configs if agent_id is None or config.id == agent_id]


@pytest.mark.asyncio
async def test_list_tenant_agent_display_name_settings_uses_configs_without_building_agents(monkeypatch) -> None:
    monkeypatch.setattr(tenant_settings, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(
        tenant_settings,
        "get_agent_display_name_overrides",
        AsyncMock(return_value={"MainAgent": "Acme Copilot"}),
    )

    response = await tenant_settings.list_tenant_agent_display_name_settings()

    assert response.model_dump() == {
        "agents": [
            {
                "id": MAIN_AGENT_ID,
                "name": "MainAgent",
                "default_display_name": "AI Agent",
                "override_display_name": "Acme Copilot",
            },
            {
                "id": RESEARCH_AGENT_ID,
                "name": "ResearchAgent",
                "default_display_name": "Research Agent",
                "override_display_name": None,
            },
        ]
    }


@pytest.mark.asyncio
async def test_get_tenant_agent_display_name_setting_uses_active_config(monkeypatch) -> None:
    monkeypatch.setattr(tenant_settings, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(
        tenant_settings,
        "get_agent_display_name_overrides",
        AsyncMock(return_value={"MainAgent": "Acme Copilot"}),
    )

    response = await tenant_settings.get_tenant_agent_display_name_setting(id=MAIN_AGENT_ID)

    assert response.model_dump() == {
        "id": MAIN_AGENT_ID,
        "name": "MainAgent",
        "default_display_name": "AI Agent",
        "override_display_name": "Acme Copilot",
    }


@pytest.mark.asyncio
async def test_get_tenant_agent_display_name_setting_rejects_inactive_agent(monkeypatch) -> None:
    monkeypatch.setattr(tenant_settings, "get_agent_registry", lambda: _FakeRegistry())

    with pytest.raises(HTTPException) as exc_info:
        await tenant_settings.get_tenant_agent_display_name_setting(id=INACTIVE_AGENT_ID)

    assert exc_info.value.status_code == 404
    assert exc_info.value.detail == f"Agent with ID '{INACTIVE_AGENT_ID}' not found"


@pytest.mark.asyncio
async def test_put_tenant_agent_display_name_setting_persists_by_resolved_agent(monkeypatch) -> None:
    set_override = AsyncMock(return_value={"MainAgent": "Acme Copilot"})
    monkeypatch.setattr(tenant_settings, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(tenant_settings, "set_agent_display_name_override", set_override)
    monkeypatch.setattr(tenant_settings, "require_tenant_scope_or_admin_principal", AsyncMock())

    response = await tenant_settings.put_tenant_agent_display_name_setting(
        tenant_settings.TenantAgentDisplayNameUpdateRequest(display_name=" Acme Copilot "),
        id=MAIN_AGENT_ID,
        current_user=SimpleNamespace(user_id=ADMIN_USER_ID),
    )

    set_override.assert_awaited_once_with(
        "MainAgent",
        "Acme Copilot",
        updated_by=ADMIN_USER_ID,
    )
    assert response.model_dump() == {
        "id": MAIN_AGENT_ID,
        "name": "MainAgent",
        "default_display_name": "AI Agent",
        "override_display_name": "Acme Copilot",
    }


@pytest.mark.asyncio
async def test_put_tenant_agent_display_name_setting_clears_blank_override(monkeypatch) -> None:
    set_override = AsyncMock(return_value={})
    monkeypatch.setattr(tenant_settings, "get_agent_registry", lambda: _FakeRegistry())
    monkeypatch.setattr(tenant_settings, "set_agent_display_name_override", set_override)
    monkeypatch.setattr(tenant_settings, "require_tenant_scope_or_admin_principal", AsyncMock())

    response = await tenant_settings.put_tenant_agent_display_name_setting(
        tenant_settings.TenantAgentDisplayNameUpdateRequest(display_name="   "),
        id=MAIN_AGENT_ID,
        current_user=SimpleNamespace(user_id=ADMIN_USER_ID),
    )

    set_override.assert_awaited_once_with(
        "MainAgent",
        None,
        updated_by=ADMIN_USER_ID,
    )
    assert response.model_dump() == {
        "id": MAIN_AGENT_ID,
        "name": "MainAgent",
        "default_display_name": "AI Agent",
        "override_display_name": None,
    }


@pytest.mark.asyncio
async def test_get_tenant_guardrails_returns_catalog_settings(monkeypatch) -> None:
    allowed_models = ["openai/gpt-5.4-mini", "openrouter/openai/gpt-oss-safeguard-20b"]
    monkeypatch.setattr(
        tenant_settings,
        "get_guardrail_settings",
        AsyncMock(
            return_value=[
                {
                    "id": "pii_detection",
                    "label": "PII detection",
                    "description": "PII",
                    "stage": "prompt",
                    "execution_mode": "background",
                    "evaluator_type": "llm",
                    "policy": "Flag sensitive information.",
                    "default_policy": "Flag sensitive information.",
                    "replacement_message": "Blocked PII.",
                    "default_replacement_message": "Blocked PII.",
                    "model": "openai/gpt-5.4-mini",
                    "default_model": "openai/gpt-5.4-mini",
                    "config": {},
                    "default_config": {},
                    "config_schema": EMPTY_CONFIG_SCHEMA,
                    "enabled": True,
                    "default_enabled": True,
                    "available_models": allowed_models,
                    "allowed_models": allowed_models,
                    "cadence": "every_turn",
                    "available_in_catalog": True,
                    "is_custom": False,
                },
                {
                    "id": "adherence_detection",
                    "label": "Adherence detection",
                    "description": "Adherence",
                    "stage": "prompt",
                    "execution_mode": "background",
                    "evaluator_type": "llm",
                    "policy": "Flag unrelated prompts.",
                    "default_policy": "Flag unrelated prompts.",
                    "replacement_message": "Blocked adherence.",
                    "default_replacement_message": "Default blocked adherence.",
                    "model": "openai/gpt-5.4-mini",
                    "default_model": "openai/gpt-5.4-mini",
                    "config": {},
                    "default_config": {},
                    "config_schema": EMPTY_CONFIG_SCHEMA,
                    "enabled": False,
                    "default_enabled": True,
                    "available_models": allowed_models,
                    "allowed_models": allowed_models,
                    "cadence": "first_message",
                    "available_in_catalog": True,
                    "is_custom": True,
                },
                {
                    "id": "roost_open_safety",
                    "label": "ROOST Open Safety",
                    "description": "Safety",
                    "stage": "prompt",
                    "execution_mode": "background",
                    "evaluator_type": "llm",
                    "policy": "# CS policy",
                    "default_policy": "# CS policy",
                    "replacement_message": "Blocked safety.",
                    "default_replacement_message": "Blocked safety.",
                    "model": "openrouter/openai/gpt-oss-safeguard-20b",
                    "default_model": "openrouter/openai/gpt-oss-safeguard-20b",
                    "config": {},
                    "default_config": {},
                    "config_schema": EMPTY_CONFIG_SCHEMA,
                    "enabled": True,
                    "default_enabled": True,
                    "available_models": allowed_models,
                    "allowed_models": allowed_models,
                    "cadence": "first_message",
                    "available_in_catalog": True,
                    "is_custom": False,
                },
            ]
        ),
    )

    response = await tenant_settings.get_tenant_guardrails()

    assert len(response.guardrails) == 3
    assert response.guardrails[0].policy == "Flag sensitive information."
    assert response.guardrails[1].cadence == "first_message"
    assert response.guardrails[2].id == "roost_open_safety"


@pytest.mark.asyncio
async def test_put_tenant_guardrail_preserves_exact_fields(monkeypatch) -> None:
    set_setting = AsyncMock(
        return_value={
            "id": "pii_detection",
            "label": "PII detection",
            "description": "PII",
            "stage": "prompt",
            "execution_mode": "background",
            "evaluator_type": "llm",
            "policy": "  Custom policy  ",
            "default_policy": "Default policy",
            "replacement_message": "  Custom blocked message  ",
            "default_replacement_message": "Default blocked message",
            "model": "openai/gpt-5.4-mini",
            "default_model": "openai/gpt-5.4-mini",
            "config": {},
            "default_config": {},
            "config_schema": EMPTY_CONFIG_SCHEMA,
            "enabled": False,
            "default_enabled": True,
            "available_models": ["openai/gpt-5.4-mini", "openrouter/openai/gpt-oss-safeguard-20b"],
            "allowed_models": ["openai/gpt-5.4-mini", "openrouter/openai/gpt-oss-safeguard-20b"],
            "cadence": "first_message",
            "available_in_catalog": True,
            "is_custom": True,
        }
    )
    monkeypatch.setattr(tenant_settings, "set_guardrail_setting", set_setting)
    monkeypatch.setattr(tenant_settings, "require_tenant_admin_principal", AsyncMock())

    response = await tenant_settings.put_tenant_guardrail(
        tenant_settings.TenantGuardrailUpdateRequest(
            policy="  Custom policy  ",
            replacement_message="  Custom blocked message  ",
            model="openai/gpt-5.4-mini",
            config={},
            cadence="first_message",
            enabled=False,
        ),
        guardrail_id="pii_detection",
        current_user=SimpleNamespace(user_id=ADMIN_USER_ID),
    )

    set_setting.assert_awaited_once_with(
        "pii_detection",
        policy="  Custom policy  ",
        replacement_message="  Custom blocked message  ",
        model="openai/gpt-5.4-mini",
        config={},
        cadence="first_message",
        enabled=False,
        updated_by=ADMIN_USER_ID,
    )
    assert response.model_dump()["policy"] == "  Custom policy  "
    assert response.model_dump()["model"] == "openai/gpt-5.4-mini"
    assert response.model_dump()["cadence"] == "first_message"
    assert response.model_dump()["is_custom"] is True


def test_tenant_guardrail_update_rejects_padded_model_id() -> None:
    with pytest.raises(ValidationError, match="leading or trailing whitespace"):
        tenant_settings.TenantGuardrailUpdateRequest(
            policy="Custom policy",
            replacement_message="Custom blocked message",
            model=" openai/gpt-5.4-mini ",
            config={},
            cadence="every_turn",
        )


def test_tenant_guardrail_update_rejects_unknown_cadence() -> None:
    with pytest.raises(ValidationError, match="cadence"):
        tenant_settings.TenantGuardrailUpdateRequest(
            policy="Custom policy",
            replacement_message="Custom blocked message",
            model="openai/gpt-5.4-mini",
            config={},
            cadence="hourly",
        )


def test_tenant_guardrail_update_accepts_omitted_enabled() -> None:
    request = tenant_settings.TenantGuardrailUpdateRequest(
        policy="Custom policy",
        replacement_message="Custom blocked message",
        model="openai/gpt-5.4-mini",
        config={},
        cadence="every_turn",
    )

    assert request.enabled is None


@pytest.mark.asyncio
async def test_put_tenant_guardrail_resets_when_fields_match_defaults(monkeypatch) -> None:
    set_setting = AsyncMock(
        return_value={
            "id": "adherence_detection",
            "label": "Adherence detection",
            "description": "Adherence",
            "stage": "prompt",
            "execution_mode": "background",
            "evaluator_type": "llm",
            "policy": "Default policy",
            "default_policy": "Default policy",
            "replacement_message": "Default blocked message",
            "default_replacement_message": "Default blocked message",
            "model": "openai/gpt-5.4-mini",
            "default_model": "openai/gpt-5.4-mini",
            "config": {},
            "default_config": {},
            "config_schema": EMPTY_CONFIG_SCHEMA,
            "enabled": True,
            "default_enabled": True,
            "available_models": ["openai/gpt-5.4-mini", "openrouter/openai/gpt-oss-safeguard-20b"],
            "allowed_models": ["openai/gpt-5.4-mini", "openrouter/openai/gpt-oss-safeguard-20b"],
            "cadence": "first_message",
            "available_in_catalog": True,
            "is_custom": False,
        }
    )
    monkeypatch.setattr(tenant_settings, "set_guardrail_setting", set_setting)
    monkeypatch.setattr(tenant_settings, "require_tenant_admin_principal", AsyncMock())

    response = await tenant_settings.put_tenant_guardrail(
        tenant_settings.TenantGuardrailUpdateRequest(
            policy="Default policy",
            replacement_message="Default blocked message",
            model="openai/gpt-5.4-mini",
            config={},
            cadence="first_message",
        ),
        guardrail_id="adherence_detection",
        current_user=SimpleNamespace(user_id=ADMIN_USER_ID),
    )

    set_setting.assert_awaited_once_with(
        "adherence_detection",
        policy="Default policy",
        replacement_message="Default blocked message",
        model="openai/gpt-5.4-mini",
        config={},
        cadence="first_message",
        enabled=None,
        updated_by=ADMIN_USER_ID,
    )
    assert response.model_dump()["is_custom"] is False


@pytest.mark.asyncio
async def test_put_tenant_guardrail_rejects_unknown_id(monkeypatch) -> None:
    monkeypatch.setattr(tenant_settings, "require_tenant_admin_principal", AsyncMock())
    with pytest.raises(HTTPException) as exc_info:
        await tenant_settings.put_tenant_guardrail(
            tenant_settings.TenantGuardrailUpdateRequest(
                policy="Custom policy",
                replacement_message="Custom blocked message",
                model="openai/gpt-5.4-mini",
                config={},
                cadence="every_turn",
            ),
            guardrail_id="unknown",
            current_user=SimpleNamespace(user_id=ADMIN_USER_ID),
        )

    assert exc_info.value.status_code == 404


def _guardrail_payload(*, available_in_catalog: bool) -> dict:
    return {
        "id": "pii_detection",
        "label": "PII detection",
        "description": "PII",
        "stage": "prompt",
        "execution_mode": "background",
        "evaluator_type": "llm",
        "policy": "Flag sensitive information.",
        "default_policy": "Flag sensitive information.",
        "replacement_message": "Blocked PII.",
        "default_replacement_message": "Blocked PII.",
        "model": "openai/gpt-5.4-mini",
        "default_model": "openai/gpt-5.4-mini",
        "config": {},
        "default_config": {},
        "config_schema": EMPTY_CONFIG_SCHEMA,
        "cadence": "every_turn",
        "enabled": True,
        "default_enabled": True,
        "available_in_catalog": available_in_catalog,
        "available_models": ["openai/gpt-5.4-mini", "openrouter/openai/gpt-oss-safeguard-20b"],
        "allowed_models": ["openai/gpt-5.4-mini", "openrouter/openai/gpt-oss-safeguard-20b"],
        "is_custom": False,
    }


@pytest.mark.asyncio
async def test_patch_tenant_guardrail_availability_flips_catalog_flag(monkeypatch) -> None:
    set_available = AsyncMock(return_value=_guardrail_payload(available_in_catalog=False))
    monkeypatch.setattr(tenant_settings, "set_guardrail_available_in_catalog", set_available)
    monkeypatch.setattr(tenant_settings, "require_tenant_admin_principal", AsyncMock())

    response = await tenant_settings.patch_tenant_guardrail_availability(
        tenant_settings.TenantGuardrailAvailabilityUpdateRequest(available_in_catalog=False),
        guardrail_id="pii_detection",
        current_user=SimpleNamespace(user_id=ADMIN_USER_ID),
    )

    set_available.assert_awaited_once_with(
        "pii_detection",
        available=False,
        updated_by=ADMIN_USER_ID,
    )
    assert response.available_in_catalog is False


@pytest.mark.asyncio
async def test_patch_tenant_guardrail_availability_rejects_unknown_id(monkeypatch) -> None:
    monkeypatch.setattr(tenant_settings, "require_tenant_admin_principal", AsyncMock())
    with pytest.raises(HTTPException) as exc_info:
        await tenant_settings.patch_tenant_guardrail_availability(
            tenant_settings.TenantGuardrailAvailabilityUpdateRequest(available_in_catalog=False),
            guardrail_id="unknown",
            current_user=SimpleNamespace(user_id=ADMIN_USER_ID),
        )

    assert exc_info.value.status_code == 404
