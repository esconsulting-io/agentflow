from __future__ import annotations

import pytest

from app.endpoints import llm as llm_endpoint
from framework.llm.model_registry import clear_spec_overrides, set_catalog_model_specs
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.mock_only]


def test_openrouter_provider_option_visible() -> None:
    option = next(option for option in llm_endpoint._api_key_provider_options() if option.provider == "openrouter")

    assert option.provider_type == "llm"
    assert option.display_name == "OpenRouter"


def test_openrouter_model_option_is_chat_only() -> None:
    option = llm_endpoint._model_option_from_id("openrouter/openai/gpt-5.4-nano")

    assert option.provider == "openrouter"
    assert option.category == "chat"
    assert option.supports_tools is True
    assert option.supported_reasoning_efforts is None


def test_llm_model_option_openapi_contract_includes_tool_capability() -> None:
    schema = llm_endpoint.LLMModelOption.model_json_schema()

    assert schema["properties"]["supports_tools"]["type"] == "boolean"
    assert "supports_tools" in schema["required"]


def test_openrouter_key_probe_defaults_to_current_openrouter_chat_model() -> None:
    set_catalog_model_specs(
        overrides={},
        discovered={},
        available_model_ids={"openrouter/openai/gpt-5.4-nano"},
        snapshot_id="catalog:test",
    )
    try:
        assert llm_endpoint._models_to_test(None, "openrouter") == ["openrouter/openai/gpt-5.4-nano"]
    finally:
        clear_spec_overrides()


def test_openrouter_key_probe_rejects_explicit_non_openrouter_model() -> None:
    with pytest.raises(ValueError, match="not supported for provider 'openrouter'"):
        llm_endpoint._models_to_test(["openai/gpt-5.4-nano"], "openrouter")


@pytest.mark.asyncio
async def test_api_key_probe_does_not_expose_provider_validation_exception() -> None:
    secret = "password=caller-controlled-diagnostic"
    principal = authenticated_principal_fixture(
        user_id=canonical_test_user_id("auth0|llm-admin"),
        tenant_name="tenant-a",
        token_scopes=["agentflow:admin"],
    )

    result = await llm_endpoint.test_api_key(
        llm_endpoint.TestAPIKeyRequest(provider=secret, api_key="not-used"),
        current_user=principal,
    )

    assert result == {"valid": False, "error": "Provider credentials are invalid."}
    assert secret not in result["error"]
