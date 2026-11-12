from __future__ import annotations

from decimal import Decimal
import json

import pytest

from app.endpoints import llm as llm_endpoint, meta
from framework.llm.model_registry import ModelSpec, ReasoningCapabilities, set_catalog_model_specs
from tests.fixtures.principals import authenticated_principal_fixture, canonical_test_user_id

pytestmark = [pytest.mark.unit, pytest.mark.fast, pytest.mark.mock_only]


def test_openrouter_provider_option_visible() -> None:
    option = next(
        option for option in llm_endpoint._api_key_provider_options(frozenset()) if option.provider == "openrouter"
    )

    assert option.provider_type == "llm"
    assert option.display_name == "OpenRouter"


def test_curated_open_weight_reasoning_route_publishes_its_effort_picker() -> None:
    """Catches both model pickers offering no reasoning control for DeepSeek V4 Flash, whose
    efforts OpenRouter publishes (high, xhigh) and whose reasoning can be turned off."""
    option = llm_endpoint._model_option_from_id("openrouter/deepseek/deepseek-v4-flash")
    available_model = meta._model_info_dict("openrouter/deepseek/deepseek-v4-flash")

    assert option.provider == "openrouter"
    assert option.category == "chat"
    assert option.supports_tools is True
    assert option.supported_reasoning_efforts == ["high", "xhigh"]
    assert option.reasoning["supports_disabled"] is True
    assert available_model is not None
    assert available_model["supportedReasoningEfforts"] == ["high", "xhigh"]


@pytest.mark.parametrize(
    ("supports_disabled", "expected"),
    [
        (True, ["none", "minimal", "low", "medium", "high", "xhigh", "max"]),
        (False, ["minimal", "low", "medium", "high", "xhigh", "max"]),
    ],
)
def test_effort_support_all_publishes_a_non_empty_picker(supports_disabled: bool, expected: list[str]) -> None:
    """effort_support="all" used to publish null — an empty picker on exactly the
    OpenRouter reasoning models this control exists for."""
    model_id = "openrouter/example/all-efforts"
    set_catalog_model_specs(
        overrides={},
        discovered={
            model_id: ModelSpec(
                provider="openrouter",
                name="All Efforts",
                context_window=128000,
                cost_per_1k_tokens={"input": Decimal("0.001"), "output": Decimal("0.002")},
                supports_tools=True,
                reasoning=ReasoningCapabilities(
                    state="supported" if supports_disabled else "mandatory",
                    effort_support="all",
                    supports_enabled=True,
                    supports_disabled=supports_disabled,
                ),
                supported_sampling_params=frozenset(),
                released_at="2026-08-22",
                catalog_source="openrouter",
            )
        },
        snapshot_id="catalog:all-efforts",
    )

    option = llm_endpoint._model_option_from_id(model_id)
    available_model = meta._model_info_dict(model_id)

    assert option.supported_reasoning_efforts == expected
    assert available_model is not None
    # Both surfaces must publish the identical set, or the two pickers disagree.
    assert available_model["supportedReasoningEfforts"] == expected
    # The provider declares no default here; consumers already tolerate null.
    assert available_model["defaultReasoningEffort"] is None
    assert option.reasoning["effort_support"] == "all"


def test_allowlist_effort_support_publishes_exactly_what_the_model_declared() -> None:
    model_id = "openrouter/example/allowlist-efforts"
    set_catalog_model_specs(
        overrides={},
        discovered={
            model_id: ModelSpec(
                provider="openrouter",
                name="Allowlist Efforts",
                context_window=128000,
                cost_per_1k_tokens={"input": Decimal("0.001"), "output": Decimal("0.002")},
                supports_tools=True,
                reasoning=ReasoningCapabilities(
                    state="supported",
                    effort_support="allowlist",
                    supported_efforts=("none", "low", "high"),
                    default_effort="low",
                    supports_enabled=True,
                    supports_disabled=True,
                ),
                supported_sampling_params=frozenset(),
                released_at="2026-08-22",
                catalog_source="openrouter",
            )
        },
        snapshot_id="catalog:allowlist-efforts",
    )

    option = llm_endpoint._model_option_from_id(model_id)
    available_model = meta._model_info_dict(model_id)

    assert option.supported_reasoning_efforts == ["none", "low", "high"]
    assert available_model is not None
    assert available_model["supportedReasoningEfforts"] == ["none", "low", "high"]
    assert available_model["defaultReasoningEffort"] == "low"


def test_models_without_an_effort_selector_still_publish_null() -> None:
    """effort_support="none"/"unknown" has no picker to render; null stays null."""
    model_id = "openrouter/example/no-selector"
    set_catalog_model_specs(
        overrides={},
        discovered={
            model_id: ModelSpec(
                provider="openrouter",
                name="No Selector",
                context_window=128000,
                cost_per_1k_tokens={"input": Decimal("0.001"), "output": Decimal("0.002")},
                supports_tools=True,
                reasoning=ReasoningCapabilities(
                    state="supported",
                    effort_support="none",
                    supports_enabled=True,
                    supports_disabled=True,
                ),
                supported_sampling_params=frozenset(),
                released_at="2026-08-22",
                catalog_source="openrouter",
            )
        },
        snapshot_id="catalog:no-selector",
    )

    assert llm_endpoint._model_option_from_id(model_id).supported_reasoning_efforts is None
    available_model = meta._model_info_dict(model_id)
    assert available_model is not None
    assert available_model["supportedReasoningEfforts"] is None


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
