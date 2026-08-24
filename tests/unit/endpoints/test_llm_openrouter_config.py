from __future__ import annotations

from decimal import Decimal
import json

import pytest

from app.endpoints import llm as llm_endpoint, meta
from framework.llm.model_registry import ModelSpec, set_catalog_model_specs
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


def test_model_catalog_apis_add_exact_rates_without_changing_legacy_numbers() -> None:
    model_id = "openrouter/example/exact-rate"
    exact_rate = Decimal("0.1234567891234567890123456789")
    set_catalog_model_specs(
        overrides={},
        discovered={
            model_id: ModelSpec(
                provider="openrouter",
                name="Exact Rate",
                context_window=128000,
                cost_per_1k_tokens={"input": exact_rate, "output": exact_rate},
                supports_tools=True,
                supported_sampling_params=frozenset(),
                released_at="2026-08-22",
                catalog_source="openrouter",
            )
        },
        snapshot_id="catalog:exact-rate",
    )
    model_option = llm_endpoint._model_option_from_id(model_id).model_dump(mode="json")
    available_model = meta._model_info_dict(model_id)

    assert isinstance(model_option["cost_per_1k_tokens"]["input"], float)
    assert model_option["cost_per_1k_tokens_exact"]["input"] == str(exact_rate)
    assert available_model is not None
    assert isinstance(available_model["costPer1kTokens"]["input"], float)
    assert available_model["costPer1kTokensExact"]["input"] == str(exact_rate)
    assert str(exact_rate) in json.dumps(model_option, separators=(",", ":"))
    assert str(exact_rate) in json.dumps(available_model, separators=(",", ":"))


def test_openrouter_key_probe_defaults_to_current_openrouter_chat_model() -> None:
    set_catalog_model_specs(
        overrides={},
        discovered={},
        available_model_ids={"openrouter/openai/gpt-5.4-nano"},
        snapshot_id="catalog:test",
    )
    assert llm_endpoint._models_to_test(None, "openrouter") == ["openrouter/openai/gpt-5.4-nano"]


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
