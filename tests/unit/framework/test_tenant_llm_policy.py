from __future__ import annotations

import contextlib
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agentflow_core.identity.principal import AuthenticatedPrincipal
from agentflow_core.llm.billing.provider_rate_cards import ProviderRateCard, ProviderRateEntry
from agentflow_core.llm.helper_models import AgentFlowLLMHelper
from agentflow_core.llm.model_registry import (
    ModelSpec,
    get_default_enabled_model_ids,
    get_model_provider,
    is_agentflow_model_catalog_id,
)
from agentflow_core.llm.providers.bedrock_access import BEDROCK_DISCOVERED_MODEL_IDS_KEY
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy, TenantModelPolicyError
from agentflow_core.llm.tenant_resolution import get_available_guardrail_model_ids
from agentflow_core.tenant_models import model_settings
from agentflow_core.tenant_models.model_settings import (
    SUPPORTED_EMBEDDING_MODEL_IDS,
    SUPPORTED_PROVIDER_IDS,
    get_supported_byo_model_ids,
)
from agentflow_core.tenant_models.tenant_llm_service import TenantLLMService, openrouter_litellm_params
from agentflow_core.utils.principal_ref import PrincipalRef
from tests.fixtures.tenant_model_policy import helper_assignments, use_platform_provider_keys

_CATALOG_DISCOVERED_MODEL_ID = "openrouter/example/new-model"
_DEFAULT_OPENROUTER_MODEL_IDS = {
    "openrouter/cohere/north-mini-code:free",
    "openrouter/deepseek/deepseek-v4-flash",
    "openrouter/deepseek/deepseek-v4-pro",
    "openrouter/google/gemma-3-27b-it",
    "openrouter/meta-llama/llama-3.3-70b-instruct",
    "openrouter/meta/muse-spark-1.1",
    "openrouter/minimax/minimax-m3",
    "openrouter/mistralai/codestral-2508",
    "openrouter/mistralai/mistral-large-2512",
    "openrouter/moonshotai/kimi-k3",
    "openrouter/openai/gpt-oss-safeguard-20b",
    "openrouter/poolside/laguna-s-2.1",
    "openrouter/qwen/qwen3-235b-a22b-thinking-2507",
    "openrouter/qwen/qwen3.7-max",
    "openrouter/thinkingmachines/inkling",
    "openrouter/z-ai/glm-5.2",
}


@contextlib.asynccontextmanager
async def _committing_begin(session):
    """Fake an owned write_scope transaction: it commits only when its block exits cleanly."""
    yield
    await session.commit()


def _byo_policy(
    *,
    allowed: set[str],
    disabled_models: set[str] | None = None,
    enabled_embedding_models: set[str] | None = None,
) -> TenantModelPolicy:
    return TenantModelPolicy(
        mode="byo",
        configured_providers=frozenset(
            provider for model in allowed if (provider := get_model_provider(model, default=""))
        ),
        allowed_models=frozenset(allowed),
        enabled_models=frozenset(model for model in allowed if is_agentflow_model_catalog_id(model)),
        disabled_models=frozenset(disabled_models or set()),
        enabled_embedding_models=frozenset(
            SUPPORTED_EMBEDDING_MODEL_IDS if enabled_embedding_models is None else enabled_embedding_models
        ),
    )


def _runtime_model_principal(allowed_models: list[str]) -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(
        identity=PrincipalRef(
            kind="human",
            provider="test",
            issuer="https://identity.example",
            subject="model-policy-user",
        ),
        tenant_name="tenant-a",
        runtime_provider="runtime-test",
        runtime_scope_path=({"scope_id": "restricted-scope"},),
        runtime_effective_config={"modelAccess": {"allowedModels": allowed_models}},
    )


def _install_catalog_discovered_model(
    register, *, supports_tools: bool = False, supports_json_schema: bool = False
) -> str:
    register(
        {
            _CATALOG_DISCOVERED_MODEL_ID: ModelSpec(
                "Example New Model",
                131072,
                "openrouter",
                cost_per_1k_tokens={"input": 0.001, "output": 0.002, "cached": 0.001, "cache_write": 0.001},
                supports_tools=supports_tools,
                supports_json_schema_response_format=supports_json_schema,
                supported_sampling_params=frozenset(),
                released_at="2026-07-04",
                catalog_source="openrouter",
            )
        }
    )
    return _CATALOG_DISCOVERED_MODEL_ID


def _install_unpriced_catalog_model(register, provider: str) -> str:
    model_id = f"{provider}/receipt-priced-model"
    register(
        {
            model_id: ModelSpec(
                "Receipt-priced Model",
                131072,
                provider,
                cost_per_1k_tokens=None,
                supports_tools=True,
                released_at="2026-08-21",
                catalog_source=provider,
            )
        }
    )
    return model_id


def _install_non_json_openai_model(register) -> str:
    model_id = "openai/example/non-json-model"
    register(
        {
            model_id: ModelSpec(
                "Example Non-JSON Model",
                131072,
                "openai",
                cost_per_1k_tokens={"input": 0.001, "output": 0.002, "cached": 0.001, "cache_write": 0.001},
                supported_sampling_params=frozenset(),
                released_at="2026-07-05",
                catalog_source="openai",
            )
        }
    )
    return model_id


def _chat_rate_card(
    *model_ids: str,
    meters: tuple[str, ...] = (
        "input_tokens",
        "output_tokens",
        "cached_input_tokens",
        "cache_write_input_tokens",
    ),
) -> ProviderRateCard:
    return ProviderRateCard(
        rate_card_id="rate-card-openai-test",
        billing_scope_id="billing-scope-openai-test",
        provider="openai",
        source="openai-pricing",
        source_version="2026-08-23",
        currency="USD",
        effective_from=datetime(2026, 8, 23, tzinfo=UTC),
        entries=tuple(
            ProviderRateEntry(
                model=model_id,
                operation="chat_completion",
                meter=meter,
                unit="token",
                unit_size=Decimal(1_000_000),
                unit_price=Decimal("1"),
                dimensions={},
            )
            for model_id in model_ids
            for meter in meters
        ),
    )


@pytest.mark.parametrize(
    "meters",
    [
        ("input_tokens", "output_tokens", "cached_input_tokens"),
        ("input_tokens", "output_tokens"),
    ],
)
def test_chat_rate_card_allows_missing_cache_meters(meters: tuple[str, ...]) -> None:
    model_id = "openai/gpt-5.4"
    rate_card = _chat_rate_card(model_id, meters=meters)

    entries = TenantLLMService._rate_card_entries_for_model_operation(rate_card, model_id)

    assert {entry.meter for entry in entries} == set(meters)


@pytest.mark.parametrize("missing_meter", ["input_tokens", "output_tokens"])
def test_chat_rate_card_requires_exact_input_and_output(missing_meter: str) -> None:
    model_id = "openai/gpt-5.4"
    rate_card = _chat_rate_card(
        model_id,
        meters=tuple(
            meter
            for meter in (
                "input_tokens",
                "output_tokens",
                "cached_input_tokens",
                "cache_write_input_tokens",
            )
            if meter != missing_meter
        ),
    )

    assert TenantLLMService._rate_card_entries_for_model_operation(rate_card, model_id) == ()


def test_default_openrouter_selection_matches_the_curated_seed() -> None:
    default_openrouter_models = {
        model_id for model_id in get_default_enabled_model_ids() if model_id.startswith("openrouter/")
    }

    assert default_openrouter_models == _DEFAULT_OPENROUTER_MODEL_IDS


def test_guardrail_model_ids_use_enabled_strict_schema_chat_models(register_model_specs) -> None:
    non_json_model = _install_non_json_openai_model(register_model_specs)
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset({"openai"}),
        allowed_models=frozenset(),
        enabled_models=frozenset({non_json_model, "openai/gpt-5.4-mini"}),
    )

    assert get_available_guardrail_model_ids(policy) == {"openai/gpt-5.4-mini"}


def test_guardrail_model_ids_include_enabled_models_without_tools(register_model_specs) -> None:
    discovered_id = _install_catalog_discovered_model(register_model_specs, supports_json_schema=True)
    platform_policy = TenantModelPolicy(
        mode="platform",
        configured_providers=SUPPORTED_PROVIDER_IDS,
        allowed_models=frozenset(),
        enabled_models=frozenset({discovered_id}),
    )
    assert get_available_guardrail_model_ids(platform_policy) == {discovered_id}

    byo_policy = _byo_policy(allowed={discovered_id})
    assert get_available_guardrail_model_ids(byo_policy) == {discovered_id}

    disabled_policy = _byo_policy(allowed={discovered_id}, disabled_models={discovered_id})
    assert get_available_guardrail_model_ids(disabled_policy) == set()


async def test_resolve_model_keeps_tool_requirement_for_normal_json_schema_requests(register_model_specs) -> None:
    discovered_id = _install_catalog_discovered_model(register_model_specs, supports_json_schema=True)
    policy = _byo_policy(allowed={discovered_id})
    service = TenantLLMService()

    with pytest.raises(TenantModelPolicyError, match="disabled"):
        await service.resolve_model(
            "tenant-a",
            discovered_id,
            allow_fallback=False,
            require_json_schema=True,
            effective_policy=policy,
        )


async def test_resolve_model_allows_explicit_byo_model() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={"anthropic/claude-haiku-4-5-20251001"}))

    resolved = await service.resolve_model(
        "tenant-a",
        "anthropic/claude-haiku-4-5-20251001",
        allow_fallback=False,
    )

    assert resolved.model == "anthropic/claude-haiku-4-5-20251001"
    assert resolved.was_remapped is False


async def test_resolve_model_blocks_disallowed_explicit_model() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={"anthropic/claude-haiku-4-5-20251001"}))

    with pytest.raises(TenantModelPolicyError):
        await service.resolve_model(
            "tenant-a",
            "openai/gpt-5.4",
            allow_fallback=False,
        )


async def test_resolve_model_applies_authenticated_runtime_model_restrictions() -> None:
    allowed_for_tenant = "anthropic/claude-haiku-4-5-20251001"
    restricted_for_principal = "openai/gpt-5.4"
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=_byo_policy(allowed={allowed_for_tenant, restricted_for_principal})
    )

    with pytest.raises(TenantModelPolicyError, match="disabled in tenant"):
        await service.resolve_model(
            "tenant-a",
            restricted_for_principal,
            principal=_runtime_model_principal([allowed_for_tenant]),
            allow_fallback=False,
        )

    service.get_model_policy.assert_awaited_once_with("tenant-a")


async def test_resolve_helper_model_applies_authenticated_runtime_model_restrictions() -> None:
    helper = AgentFlowLLMHelper.AUTOCOMPLETE
    configured_model = "openai/gpt-5.4"
    service = TenantLLMService()
    service.get_model_policy_with_helpers = AsyncMock(
        return_value=(_byo_policy(allowed={configured_model}), {helper.value: configured_model})
    )
    service._require_provider_model_entitlement = AsyncMock()

    resolved = await service.resolve_helper_model(
        "tenant-a",
        helper,
        principal=_runtime_model_principal(["anthropic/claude-haiku-4-5-20251001"]),
    )

    assert resolved is None
    service._require_provider_model_entitlement.assert_not_awaited()


async def test_resolve_model_rejects_whitespace_repaired_model_id() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={"openai/gpt-5.4"}))

    with pytest.raises(TenantModelPolicyError, match="leading or trailing whitespace"):
        await service.resolve_model(
            "tenant-a",
            " openai/gpt-5.4 ",
            allow_fallback=False,
        )

    service.get_model_policy.assert_not_awaited()


async def test_resolve_model_rejects_unsupported_platform_model_even_with_fallback() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=TenantModelPolicy(
            mode="platform",
            configured_providers=SUPPORTED_PROVIDER_IDS,
            allowed_models=frozenset(),
        )
    )

    with pytest.raises(TenantModelPolicyError, match="Unsupported model"):
        await service.resolve_model("tenant-a", "openai/not-real")


async def test_resolve_model_rejects_unqualified_platform_model_alias() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=TenantModelPolicy(
            mode="platform",
            configured_providers=SUPPORTED_PROVIDER_IDS,
            allowed_models=frozenset(),
        )
    )

    with pytest.raises(TenantModelPolicyError, match="provider-qualified"):
        await service.resolve_model("tenant-a", "gpt-5.4", allow_fallback=False)


async def test_resolve_model_runs_admin_enabled_discovered_platform_model(monkeypatch, register_model_specs) -> None:
    model_id = _install_catalog_discovered_model(register_model_specs, supports_tools=True)
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=TenantModelPolicy(
            mode="platform",
            configured_providers=SUPPORTED_PROVIDER_IDS,
            allowed_models=frozenset(),
            enabled_models=frozenset({model_id}),
        )
    )

    resolved = await service.resolve_model(
        "tenant-a",
        model_id,
        allow_fallback=False,
        require_tools=True,
    )

    assert resolved.model == model_id
    assert resolved.was_remapped is False


@pytest.mark.parametrize("mode", ["platform", "byo"])
async def test_resolve_model_rejects_tool_incompatible_chat_model_even_when_selected(
    mode: str, register_model_specs
) -> None:
    model_id = _install_catalog_discovered_model(register_model_specs, supports_tools=False)
    service = TenantLLMService()
    policy = TenantModelPolicy(
        mode=mode,
        configured_providers=frozenset({"openrouter"}) if mode == "byo" else frozenset(),
        allowed_models=frozenset({model_id}) if mode == "byo" else frozenset(),
        enabled_models=frozenset({model_id}),
    )
    service.get_model_policy = AsyncMock(return_value=policy)

    with pytest.raises(TenantModelPolicyError, match="Unsupported|disabled"):
        await service.resolve_model("tenant-a", model_id, allow_fallback=False)


async def test_resolve_model_remaps_default_chat_to_allowed_byo_model() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={"gemini/gemini-3.5-flash-lite"}))

    resolved = await service.resolve_model("tenant-a", "openai/gpt-5.4")

    assert resolved.model == "gemini/gemini-3.5-flash-lite"
    assert resolved.was_remapped is True


async def test_resolve_model_fallback_uses_cheapest_capable_chat_model() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=_byo_policy(
            allowed={
                "anthropic/claude-haiku-4-5-20251001",
                "anthropic/claude-opus-4-6",
                "anthropic/claude-opus-4-8",
            }
        )
    )

    resolved = await service.resolve_model("tenant-a", "openai/gpt-5.4")

    assert resolved.model == "anthropic/claude-haiku-4-5-20251001"
    assert resolved.was_remapped is True


async def test_direct_provider_fallback_never_routes_through_openrouter() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=_byo_policy(
            allowed={
                "openrouter/poolside/laguna-s-2.1",
                "anthropic/claude-opus-4-6",
            }
        )
    )

    resolved = await service.resolve_model("tenant-a", "openai/gpt-5.4")

    assert resolved.model == "anthropic/claude-opus-4-6"
    assert get_model_provider(resolved.model) != "openrouter"


async def test_direct_provider_fallback_fails_when_only_openrouter_is_allowed() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={"openrouter/poolside/laguna-s-2.1"}))

    with pytest.raises(TenantModelPolicyError, match="no allowed chat model"):
        await service.resolve_model("tenant-a", "openai/gpt-5.4")


async def test_resolve_model_uses_request_scoped_effective_policy() -> None:
    service = TenantLLMService()
    bedrock_model = "bedrock/anthropic.claude-sonnet-5-5"
    effective_policy = _byo_policy(allowed={bedrock_model})
    service.get_model_policy = AsyncMock(side_effect=AssertionError("persisted policy should not be reloaded"))

    resolved = await service.resolve_model(
        "fabrikam",
        "openai/gpt-5.4-mini",
        require_json_schema=True,
        effective_policy=effective_policy,
    )

    assert resolved.model == bedrock_model
    assert resolved.policy is effective_policy
    assert resolved.was_remapped is True
    service.get_model_policy.assert_not_awaited()


async def test_resolve_model_fallback_requires_tool_capability(register_model_specs) -> None:
    non_tool_model = _install_catalog_discovered_model(register_model_specs)
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={non_tool_model, "openai/gpt-5.4"}))

    resolved = await service.resolve_model("tenant-a", non_tool_model, require_tools=True)

    assert resolved.model == "openai/gpt-5.4"
    assert resolved.was_remapped is True


async def test_resolve_model_rejects_policy_without_tool_capable_fallback(register_model_specs) -> None:
    non_tool_model = _install_catalog_discovered_model(register_model_specs)
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={non_tool_model}))

    with pytest.raises(TenantModelPolicyError, match="no allowed chat model with tool calling support"):
        await service.resolve_model("tenant-a", non_tool_model, require_tools=True)


async def test_resolve_model_fallback_requires_json_schema_capability(register_model_specs) -> None:
    non_json_model = _install_non_json_openai_model(register_model_specs)
    bedrock_model = "bedrock/anthropic.claude-sonnet-5-5"
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={non_json_model, bedrock_model}))

    resolved = await service.resolve_model(
        "tenant-a",
        non_json_model,
        require_json_schema=True,
    )

    assert resolved.model == bedrock_model
    assert resolved.was_remapped is True


async def test_resolve_model_rejects_policy_without_json_schema_fallback(register_model_specs) -> None:
    non_json_model = _install_non_json_openai_model(register_model_specs)
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={non_json_model}))

    with pytest.raises(TenantModelPolicyError, match="strict JSON-schema responses"):
        await service.resolve_model(
            "tenant-a",
            non_json_model,
            require_json_schema=True,
        )


async def test_resolve_model_enforces_json_schema_capability_without_tenant(register_model_specs) -> None:
    non_json_model = _install_non_json_openai_model(register_model_specs)

    with pytest.raises(TenantModelPolicyError, match="strict JSON-schema responses"):
        await TenantLLMService().resolve_model(
            None,
            non_json_model,
            require_json_schema=True,
        )


@pytest.mark.parametrize("tenant_id", [None, "tenant-a"])
async def test_json_object_model_selection_rejects_schema_only_model(tenant_id: str | None) -> None:
    service = TenantLLMService()
    model = "anthropic/claude-sonnet-4-6"
    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={model, "openai/gpt-5.4-mini"}))
    with pytest.raises(TenantModelPolicyError, match="JSON object responses"):
        await service.resolve_model(tenant_id, model, allow_fallback=False, require_json_object=True)


async def test_json_object_fallback_skips_schema_only_models_and_fails_without_a_compatible_candidate() -> None:
    service = TenantLLMService()
    model = "anthropic/claude-sonnet-4-6"
    compatible = "openai/gpt-5.4-mini"
    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={model, compatible}))
    resolved = await service.resolve_model("tenant-a", model, require_json_object=True)
    assert resolved.model == compatible
    assert resolved.was_remapped is True

    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={model}))
    with pytest.raises(TenantModelPolicyError, match="JSON object responses"):
        await service.resolve_model("tenant-a", model, require_json_object=True)


async def test_resolve_model_does_not_remap_embedding_to_chat_model() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={"anthropic/claude-haiku-4-5-20251001"}))

    with pytest.raises(TenantModelPolicyError, match="no allowed embedding model"):
        await service.resolve_model("tenant-a", "openai/text-embedding-3-small")


async def test_resolve_model_blocks_disabled_platform_model_when_fallback_is_not_allowed() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=TenantModelPolicy(
            mode="platform",
            configured_providers=SUPPORTED_PROVIDER_IDS,
            allowed_models=frozenset(),
            disabled_models=frozenset({"openai/gpt-5.4"}),
        )
    )

    with pytest.raises(TenantModelPolicyError, match="disabled"):
        await service.resolve_model("tenant-a", "openai/gpt-5.4", allow_fallback=False)


async def test_resolve_model_remaps_disabled_platform_model_to_enabled_model() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=TenantModelPolicy(
            mode="platform",
            configured_providers=SUPPORTED_PROVIDER_IDS,
            allowed_models=frozenset(),
            disabled_models=frozenset({"openai/gpt-5.4"}),
        )
    )

    resolved = await service.resolve_model("tenant-a", "openai/gpt-5.4")

    assert resolved.model != "openai/gpt-5.4"
    assert resolved.policy.is_model_enabled(resolved.model)
    assert resolved.was_remapped is True


async def test_resolve_model_skips_disabled_byo_fallback_candidate() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=_byo_policy(
            allowed={"anthropic/claude-opus-4-8", "anthropic/claude-haiku-4-5-20251001"},
            disabled_models={"anthropic/claude-opus-4-8"},
        )
    )

    resolved = await service.resolve_model("tenant-a", "openai/gpt-5.4")

    assert resolved.model == "anthropic/claude-haiku-4-5-20251001"
    assert resolved.was_remapped is True


def test_validate_model_list_rejects_old_google_gemini_model_ids() -> None:
    with pytest.raises(ValueError, match="Unsupported model"):
        TenantLLMService._validate_model_list(["google/gemini-3.5-flash-lite"], "google")


def test_validate_model_list_rejects_whitespace_repair() -> None:
    with pytest.raises(ValueError, match="leading or trailing whitespace"):
        TenantLLMService._validate_model_list([" openai/gpt-5.4-mini "], "openai")


def test_validate_model_list_rejects_duplicates() -> None:
    with pytest.raises(ValueError, match="Duplicate BYO model id"):
        TenantLLMService._validate_model_list(["openai/gpt-5.4-mini", "openai/gpt-5.4-mini"], "openai")


def test_validate_model_list_preserves_only_explicitly_retained_unavailable_ids() -> None:
    retired_model = "openai/gpt-retired"

    with pytest.raises(ValueError, match="Unsupported model"):
        TenantLLMService._validate_model_list([retired_model], "openai")

    assert TenantLLMService._validate_model_list(
        [retired_model],
        "openai",
        retained_model_ids={retired_model},
    ) == [retired_model]


async def test_build_model_policy_preserves_retired_persisted_byo_model() -> None:
    retired_model = "openai/gpt-retired"
    config = SimpleNamespace(
        key_source="tenant",
        encrypted_api_key="encrypted-openai",
        provider="openai",
        allowed_models=[retired_model],
    )

    policy = await TenantLLMService()._build_model_policy_from_configs("byo", [config])

    assert policy.allowed_models == frozenset({retired_model})


async def test_build_model_policy_rejects_retired_model_under_wrong_provider() -> None:
    config = SimpleNamespace(
        key_source="tenant",
        encrypted_api_key="encrypted-openai",
        provider="openai",
        allowed_models=["anthropic/claude-retired"],
    )

    with pytest.raises(ValueError, match="does not belong to provider"):
        await TenantLLMService()._build_model_policy_from_configs("byo", [config])


async def test_catalog_priced_openrouter_model_survives_save_reload_and_runtime_resolution(
    register_model_specs,
) -> None:
    model_id = "openrouter/example/receipt-priced-model"
    register_model_specs(
        {
            model_id: ModelSpec(
                "Receipt-priced Model",
                131072,
                "openrouter",
                cost_per_1k_tokens={
                    "input": Decimal("0.001"),
                    "output": Decimal("0.002"),
                    "cached": None,
                    "cache_write": None,
                },
                supports_tools=True,
                released_at="2026-08-21",
                catalog_source="openrouter",
            )
        }
    )
    service = TenantLLMService()
    stored_configs: list[object] = []
    query_result = MagicMock()
    query_result.scalar_one_or_none.return_value = None
    session = MagicMock()
    session.execute = AsyncMock(return_value=query_result)
    session.add.side_effect = stored_configs.append
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.flush = AsyncMock()
    session.begin = MagicMock(side_effect=lambda: _committing_begin(session))
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    database = SimpleNamespace(async_session_factory=MagicMock(return_value=session))

    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id: str):
        yield database

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]
    service._get_encryption = MagicMock()
    service._get_encryption.return_value.encrypt.return_value = "encrypted-openrouter-key"
    service._lock_model_policy_state_in_session = AsyncMock(
        return_value=SimpleNamespace(
            mode="platform",
            disabled_providers=frozenset(),
            enabled_models=frozenset({model_id}),
            disabled_models=frozenset(),
        )
    )
    service._validate_active_byo_policy_in_session = AsyncMock()
    service._register_byo_billing_scope = AsyncMock()  # type: ignore[method-assign]

    saved = await service.save_tenant_key(
        "tenant-a",
        "openrouter",
        "sk-or-test",
        "user-a",
        allowed_models=[model_id],
    )

    assert stored_configs == [saved]
    assert saved.allowed_models == [model_id]
    reloaded_config = SimpleNamespace(
        provider=str(saved.provider),
        key_source=str(saved.key_source),
        encrypted_api_key=str(saved.encrypted_api_key),
        allowed_models=list(saved.allowed_models),
        model_preferences=saved.model_preferences,
    )
    reloaded = service._with_model_availability(
        await service._build_model_policy_from_configs("byo", [reloaded_config]),  # type: ignore[list-item]
        disabled_providers=frozenset(),
        enabled_models=frozenset({model_id}),
        disabled_models=frozenset(),
    )
    resolved = await service.resolve_model(
        "tenant-a",
        model_id,
        allow_fallback=False,
        require_tools=True,
        effective_policy=reloaded,
    )

    assert resolved.model == model_id
    assert resolved.policy.allowed_models == frozenset({model_id})


def test_unpriced_direct_provider_model_passes_static_byo_validation_for_scope_pricing(register_model_specs) -> None:
    model_id = _install_unpriced_catalog_model(register_model_specs, "openai")

    assert TenantLLMService._validate_model_list([model_id], "openai") == [model_id]


async def test_first_byo_credential_uses_code_prices_without_scope_import(monkeypatch) -> None:
    service = TenantLLMService()
    stored_configs: list[object] = []
    query_result = MagicMock()
    query_result.scalar_one_or_none.return_value = None
    session = MagicMock()
    session.execute = AsyncMock(return_value=query_result)
    session.add.side_effect = stored_configs.append
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.flush = AsyncMock()
    session.begin = MagicMock(side_effect=lambda: _committing_begin(session))
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    database = SimpleNamespace(async_session_factory=MagicMock(return_value=session))

    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id: str):
        yield database

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]
    service._get_encryption = MagicMock()
    service._get_encryption.return_value.encrypt.return_value = "encrypted-openai-key"
    service._lock_model_policy_state_in_session = AsyncMock(return_value=SimpleNamespace(mode="platform"))
    service._validate_active_byo_policy_in_session = AsyncMock()
    service._register_byo_billing_scope = AsyncMock()  # type: ignore[method-assign]
    pricing_lookup = AsyncMock(side_effect=AssertionError("credential-only setup must not require a rate card"))
    monkeypatch.setattr("sqlalchemy.ext.asyncio.create_async_engine", pricing_lookup)

    saved = await service.save_tenant_key(
        "tenant-a",
        "openai",
        "sk-new",
        "user-a",
        allowed_models=[],
    )

    assert stored_configs == [saved]
    assert saved.allowed_models == []
    assert saved.pricing_authorization == "standard_list"
    pricing_lookup.assert_not_awaited()
    session.commit.assert_awaited_once()


async def test_save_tenant_key_rejects_only_new_byo_models_missing_from_credential_scope_card(monkeypatch) -> None:
    service = TenantLLMService()
    retained_model = "openai/gpt-5.4"
    new_model = "openai/gpt-5.4-mini"
    existing = SimpleNamespace(
        uuid="0d4d80de-bbe5-4276-8ff3-56e9de19096e",
        provider="openai",
        encrypted_api_key="encrypted-old-key",
        allowed_models=[retained_model],
        model_preferences=None,
        key_source="tenant",
        key_fingerprint=service._key_metadata("sk-new")[1],
        pricing_authorization="standard_list",
        is_active=True,
        archived_at=None,
    )
    query_result = MagicMock()
    query_result.scalar_one_or_none.return_value = existing
    session = MagicMock()
    session.execute = AsyncMock(return_value=query_result)
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.flush = AsyncMock()
    session.begin = MagicMock(side_effect=lambda: _committing_begin(session))
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    database = SimpleNamespace(async_session_factory=MagicMock(return_value=session))

    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id: str):
        yield database

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]
    service._get_encryption = MagicMock()
    service._get_encryption.return_value.encrypt.return_value = "encrypted-new-key"
    service._lock_model_policy_state_in_session = AsyncMock(return_value=SimpleNamespace(mode="platform"))
    service._validate_active_byo_policy_in_session = AsyncMock()
    service._register_byo_billing_scope = AsyncMock()  # type: ignore[method-assign]
    catalog_price = MagicMock(return_value=_chat_rate_card(retained_model))
    monkeypatch.setattr(model_settings, "code_catalog_rate_card", catalog_price)

    with pytest.raises(ValueError, match=f"Unavailable BYO model id: {new_model!r}"):
        await service.save_tenant_key(
            "tenant-a",
            "openai",
            "sk-new",
            "user-a",
            allowed_models=[retained_model, new_model],
        )

    assert existing.encrypted_api_key == "encrypted-old-key"
    assert existing.allowed_models == [retained_model]
    catalog_price.assert_called_once()
    session.commit.assert_not_awaited()


async def test_save_tenant_key_can_remove_retained_byo_model_without_current_card(monkeypatch) -> None:
    service = TenantLLMService()
    retained_model = "openai/gpt-5.4"
    existing = SimpleNamespace(
        uuid="0d4d80de-bbe5-4276-8ff3-56e9de19096e",
        provider="openai",
        encrypted_api_key="encrypted-old-key",
        allowed_models=[retained_model],
        model_preferences=None,
        key_source="tenant",
        key_fingerprint=service._key_metadata("sk-new")[1],
        pricing_authorization="standard_list",
        is_active=True,
        archived_at=None,
    )
    query_result = MagicMock()
    query_result.scalar_one_or_none.return_value = existing
    session = MagicMock()
    session.execute = AsyncMock(return_value=query_result)
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.flush = AsyncMock()
    session.begin = MagicMock(side_effect=lambda: _committing_begin(session))
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    database = SimpleNamespace(async_session_factory=MagicMock(return_value=session))

    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id: str):
        yield database

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]
    service._get_encryption = MagicMock()
    service._get_encryption.return_value.encrypt.return_value = "encrypted-new-key"
    service._lock_model_policy_state_in_session = AsyncMock(return_value=SimpleNamespace(mode="platform"))
    service._validate_active_byo_policy_in_session = AsyncMock()
    service._register_byo_billing_scope = AsyncMock()  # type: ignore[method-assign]
    catalog_price = MagicMock(side_effect=AssertionError("removal must not query pricing"))
    monkeypatch.setattr(model_settings, "code_catalog_rate_card", catalog_price)

    saved = await service.save_tenant_key(
        "tenant-a",
        "openai",
        "sk-new",
        "user-a",
        allowed_models=[],
    )

    assert saved.allowed_models == []
    catalog_price.assert_not_called()
    session.commit.assert_awaited_once()


async def test_update_model_preferences_rejects_new_model_missing_from_credential_scope_card(monkeypatch) -> None:
    service = TenantLLMService()
    retained_model = "openai/gpt-5.4"
    new_model = "openai/gpt-5.4-mini"
    config = SimpleNamespace(
        uuid="0d4d80de-bbe5-4276-8ff3-56e9de19096e",
        provider="openai",
        encrypted_api_key="encrypted-key",
        allowed_models=[retained_model],
        model_preferences={"chat": retained_model},
        pricing_authorization="standard_list",
        updated_by_user_id=None,
    )
    query_result = MagicMock()
    query_result.scalar_one_or_none.return_value = config
    session = MagicMock()
    session.execute = AsyncMock(return_value=query_result)
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.flush = AsyncMock()
    session.begin = MagicMock(side_effect=lambda: _committing_begin(session))
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    database = SimpleNamespace(async_session_factory=MagicMock(return_value=session))

    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id: str):
        yield database

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]
    service._get_encryption = MagicMock()
    service._get_encryption.return_value.decrypt.return_value = "sk-existing"
    service._lock_model_policy_state_in_session = AsyncMock(return_value=SimpleNamespace(mode="platform"))
    service._validate_active_byo_policy_in_session = AsyncMock()
    service._register_byo_billing_scope = AsyncMock()  # type: ignore[method-assign]
    catalog_price = MagicMock(return_value=_chat_rate_card(retained_model))
    monkeypatch.setattr(model_settings, "code_catalog_rate_card", catalog_price)

    with pytest.raises(ValueError, match=f"Unavailable BYO model id: {new_model!r}"):
        await service.update_model_preferences(
            "tenant-a",
            "openai",
            {"chat": retained_model},
            "user-a",
            allowed_models=[retained_model, new_model],
        )

    assert config.allowed_models == [retained_model]
    assert config.updated_by_user_id is None
    catalog_price.assert_called_once()
    session.commit.assert_not_awaited()


async def test_update_model_preferences_can_remove_retained_model_without_current_card(monkeypatch) -> None:
    service = TenantLLMService()
    retained_model = "openai/gpt-5.4"
    config = SimpleNamespace(
        uuid="0d4d80de-bbe5-4276-8ff3-56e9de19096e",
        provider="openai",
        encrypted_api_key="encrypted-key",
        allowed_models=[retained_model],
        model_preferences={"chat": retained_model},
        pricing_authorization="standard_list",
        updated_by_user_id=None,
    )
    query_result = MagicMock()
    query_result.scalar_one_or_none.return_value = config
    session = MagicMock()
    session.execute = AsyncMock(return_value=query_result)
    session.commit = AsyncMock()
    session.refresh = AsyncMock()
    session.flush = AsyncMock()
    session.begin = MagicMock(side_effect=lambda: _committing_begin(session))
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    database = SimpleNamespace(async_session_factory=MagicMock(return_value=session))

    @contextlib.asynccontextmanager
    async def database_for_tenant(_tenant_id: str):
        yield database

    service._database_for_tenant = database_for_tenant  # type: ignore[method-assign]
    service._get_encryption = MagicMock()
    service._get_encryption.return_value.decrypt.return_value = "sk-existing"
    service._lock_model_policy_state_in_session = AsyncMock(return_value=SimpleNamespace(mode="platform"))
    service._validate_active_byo_policy_in_session = AsyncMock()
    service._register_byo_billing_scope = AsyncMock()  # type: ignore[method-assign]
    catalog_price = MagicMock(side_effect=AssertionError("removal must not query pricing"))
    monkeypatch.setattr(model_settings, "code_catalog_rate_card", catalog_price)

    updated = await service.update_model_preferences(
        "tenant-a",
        "openai",
        {"chat": retained_model},
        "user-a",
        allowed_models=[],
    )

    assert updated.allowed_models == []
    catalog_price.assert_not_called()
    session.commit.assert_awaited_once()


@pytest.mark.parametrize(
    ("disabled_providers", "enabled_models", "match"),
    [
        ([" xai"], ["openai/gpt-5.4"], "leading or trailing whitespace"),
        (None, ["openai/gpt-5.4"], "disabled_providers must be a list"),
        ("xai", ["openai/gpt-5.4"], "disabled_providers must be a list"),
        (["not-real"], ["openai/gpt-5.4"], "Unsupported disabled provider id"),
        (["xai", "xai"], ["openai/gpt-5.4"], "Duplicate disabled provider id"),
        ([], [" openai/gpt-5.4"], "leading or trailing whitespace"),
        ([], None, "enabled_models must be a list"),
        ([], "", "enabled_models must be a list"),
        ([], ["openai/not-real"], "Unsupported enabled model id"),
        ([], ["openai/gpt-5.4", "openai/gpt-5.4"], "Duplicate enabled model id"),
    ],
)
def test_validate_model_availability_rejects_exact_contract_violations(
    disabled_providers: object,
    enabled_models: object,
    match: str,
) -> None:
    with pytest.raises(ValueError, match=match):
        TenantLLMService._validate_model_availability(
            disabled_providers=disabled_providers,
            enabled_models=enabled_models,
        )


def test_validate_model_availability_allows_disabling_openai_without_affecting_embeddings() -> None:
    disabled_providers, enabled_models = TenantLLMService._validate_model_availability(
        disabled_providers=["openai"],
        enabled_models=["anthropic/claude-haiku-4-5-20251001"],
    )

    assert disabled_providers == ["openai"]
    assert enabled_models == ["anthropic/claude-haiku-4-5-20251001"]


def test_embedding_availability_ignores_chat_provider_gates() -> None:
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=SUPPORTED_PROVIDER_IDS,
        allowed_models=frozenset(),
        disabled_providers=frozenset({"openai"}),
        enabled_embedding_models=frozenset({SUPPORTED_EMBEDDING_MODEL_IDS[0]}),
    )

    assert policy.is_model_enabled(SUPPORTED_EMBEDDING_MODEL_IDS[0]) is True


async def test_resolve_embedding_model_ignores_chat_provider_gates() -> None:
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=SUPPORTED_PROVIDER_IDS,
        allowed_models=frozenset(),
        disabled_providers=frozenset({"openai"}),
        enabled_embedding_models=frozenset({SUPPORTED_EMBEDDING_MODEL_IDS[0]}),
    )

    resolved = await TenantLLMService().resolve_model(
        "tenant-a",
        SUPPORTED_EMBEDDING_MODEL_IDS[0],
        allow_fallback=False,
        effective_policy=policy,
    )

    assert resolved.model == SUPPORTED_EMBEDDING_MODEL_IDS[0]


@pytest.mark.parametrize(
    "selected_model", ["openai/text-embedding-3-large", "openrouter/openai/text-embedding-3-small"]
)
async def test_resolve_embedding_model_uses_the_selected_embedding_model(selected_model: str) -> None:
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=SUPPORTED_PROVIDER_IDS,
        allowed_models=frozenset(),
        enabled_embedding_models=frozenset({selected_model}),
    )

    resolved = await TenantLLMService().resolve_model(
        "tenant-a",
        SUPPORTED_EMBEDDING_MODEL_IDS[0],
        effective_policy=policy,
    )

    assert resolved.model == selected_model
    assert resolved.was_remapped is True


async def test_validate_explicit_embedding_model_allows_supported_platform_override() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=TenantModelPolicy(
            mode="platform",
            configured_providers=SUPPORTED_PROVIDER_IDS,
            allowed_models=frozenset(),
        )
    )

    await service.validate_explicit_embedding_model("tenant-a", "openai/text-embedding-3-large")

    service.get_model_policy.assert_awaited_once_with("tenant-a")


async def test_validate_explicit_embedding_model_requires_byo_provider_access() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=TenantModelPolicy(
            mode="byo",
            configured_providers=frozenset({"openai"}),
            allowed_models=frozenset(),
        )
    )

    with pytest.raises(TenantModelPolicyError, match="requires a configured bedrock provider"):
        await service.validate_explicit_embedding_model("tenant-a", "bedrock/amazon.titan-embed-text-v2:0")


async def test_no_tenant_model_resolution_still_enforces_queued_runtime_scope() -> None:
    from agentflow_core.context.tool_context import get_auth_principal, service_principal_context
    from agentflow_core.execution.model_policy_snapshot import (
        RuntimeModelPolicyOverlay,
        runtime_model_policy_overlay_scope,
    )
    from agentflow_core.execution.scoped_runtime import has_runtime_scope_context

    service = TenantLLMService()
    allowed_model = "openai/gpt-5.4-mini"
    with service_principal_context("tenant-a"):
        original_principal = get_auth_principal()
        with runtime_model_policy_overlay_scope(RuntimeModelPolicyOverlay(allowed_models=frozenset({allowed_model}))):
            principal = get_auth_principal()
            assert principal is not None
            assert principal.runtime_provider is None
            assert principal.runtime_scope_path == ()
            assert not has_runtime_scope_context(principal)
            resolved = await service._resolve_policy_model(None, allowed_model, allow_fallback=False)

            assert resolved.model == allowed_model
            with pytest.raises(TenantModelPolicyError, match="excluded by the active runtime scope"):
                await service._resolve_policy_model(
                    None,
                    "openai/gpt-5.4",
                    principal=original_principal,
                    allow_fallback=False,
                )


@pytest.mark.parametrize("model", ["openai/text-embedding-3-large", "bedrock/amazon.titan-embed-text-v2:0"])
@pytest.mark.parametrize("accessible", [True, False, None])
async def test_embedding_selection_marks_active_knowledge_bases_for_reindex_only_with_access(
    monkeypatch, accessible, model
) -> None:
    from agentflow_core.llm.provider_model_access import ProviderModelAccess

    monkeypatch.setattr(
        "agentflow_core.llm.tenant_resolution.resolve_provider_model_access",
        AsyncMock(return_value={model: ProviderModelAccess(accessible=accessible)}),
    )
    service = TenantLLMService()
    service.get_bedrock_accessible_model_ids = AsyncMock(
        return_value=frozenset({model}) if accessible is True else frozenset()
    )
    session = SimpleNamespace()
    session.execute = AsyncMock(
        side_effect=[
            SimpleNamespace(),
            SimpleNamespace(
                one=lambda: (
                    "platform",
                    [],
                    list(get_default_enabled_model_ids()),
                    [],
                    [SUPPORTED_EMBEDDING_MODEL_IDS[0]],
                )
            ),
            SimpleNamespace(),
            SimpleNamespace(),
        ]
    )
    session.commit = AsyncMock()

    @asynccontextmanager
    async def begin():
        # An owned write_scope transaction commits only when its block exits cleanly.
        yield
        await session.commit()

    session.begin = begin

    @asynccontextmanager
    async def session_context():
        yield session

    db = SimpleNamespace(async_session_factory=session_context)

    @asynccontextmanager
    async def database_context(_tenant_id: str):
        yield db

    service._database_for_tenant = database_context  # type: ignore[method-assign]
    service._invalidate_tenant_caches = lambda _tenant_id: None  # type: ignore[method-assign]
    enqueue_reembed = AsyncMock(return_value="memory_reembed_job")
    monkeypatch.setattr(
        "agentflow_core.tenant_models.tenant_llm_service.enqueue_memory_reembed_in_session", enqueue_reembed
    )

    if accessible is not True:
        with pytest.raises(ValueError, match="Provider credentials|Provider access could not be verified"):
            await service.set_embedding_model_availability(
                "tenant-a", enabled_embedding_models=[model], updated_by="user-a"
            )
        session.commit.assert_not_awaited()
        assert not any(str(call.args[0]).lstrip().startswith("UPDATE ") for call in session.execute.await_args_list)
        return
    await service.set_embedding_model_availability("tenant-a", enabled_embedding_models=[model], updated_by="user-a")

    executed_sql = [str(call.args[0]) for call in session.execute.await_args_list]
    assert any(
        "UPDATE knowledge_bases" in statement and "published_at IS NOT NULL AND archived_at IS NULL" in statement
        for statement in executed_sql
    )
    enqueue_reembed.assert_awaited_once_with(session, tenant_id="tenant-a")
    session.commit.assert_awaited_once()


def test_validate_model_availability_accepts_openrouter_disabled_provider() -> None:
    disabled_providers, enabled_models = TenantLLMService._validate_model_availability(
        disabled_providers=["openrouter"],
        enabled_models=["openai/gpt-5.4"],
    )

    assert disabled_providers == ["openrouter"]
    assert enabled_models == ["openai/gpt-5.4"]


def test_validate_embedding_model_selection_requires_exactly_one_supported_model() -> None:
    service = TenantLLMService()

    assert service._validate_enabled_embedding_model_ids([SUPPORTED_EMBEDDING_MODEL_IDS[0]]) == [
        SUPPORTED_EMBEDDING_MODEL_IDS[0]
    ]
    with pytest.raises(ValueError, match="exactly one embedding model"):
        service._validate_enabled_embedding_model_ids([])
    with pytest.raises(ValueError, match="exactly one embedding model"):
        service._validate_enabled_embedding_model_ids(list(SUPPORTED_EMBEDDING_MODEL_IDS[:2]))


def test_validate_model_availability_preserves_previously_enabled_unavailable_model() -> None:
    retired_model = "openrouter/provider/retired-model"

    _, enabled_models = TenantLLMService._validate_model_availability(
        disabled_providers=[],
        enabled_models=["openai/gpt-5.4", retired_model],
        retained_model_ids=frozenset({retired_model}),
    )

    assert enabled_models == ["openai/gpt-5.4", retired_model]


def test_validate_model_availability_defers_new_model_pricing_to_billing_scope(register_model_specs) -> None:
    unavailable_model = _install_unpriced_catalog_model(register_model_specs, "openai")

    assert TenantLLMService._validate_model_availability(
        disabled_providers=[],
        enabled_models=["openai/gpt-5.4", unavailable_model],
    ) == ([], ["openai/gpt-5.4", unavailable_model])


def test_validate_model_availability_does_not_count_retained_unavailable_model_as_chat_coverage() -> None:
    retired_model = "openrouter/provider/retired-model"

    with pytest.raises(ValueError, match="at least one chat model"):
        TenantLLMService._validate_model_availability(
            disabled_providers=[],
            enabled_models=[retired_model],
            retained_model_ids=frozenset({retired_model}),
        )


def test_validate_model_availability_rejects_empty_enabled_subset() -> None:
    with pytest.raises(ValueError, match="at least one chat model"):
        TenantLLMService._validate_model_availability(
            disabled_providers=[],
            enabled_models=[],
        )


def test_byo_chat_model_requires_tenant_catalog_approval() -> None:
    model = "openai/gpt-5.4"
    policy = TenantModelPolicy(
        mode="byo",
        configured_providers=frozenset({"openai"}),
        allowed_models=frozenset({model}),
        enabled_models=frozenset(),
    )

    assert policy.is_model_enabled(model) is False


def test_validate_byo_policy_ready_rejects_no_configured_providers() -> None:
    service = TenantLLMService()
    policy = TenantModelPolicy(
        mode="byo",
        configured_providers=frozenset(),
        allowed_models=frozenset(),
    )

    with pytest.raises(ValueError, match="at least one tenant LLM provider key"):
        service._validate_byo_policy_ready(policy)


async def test_build_model_policy_ignores_configs_without_encrypted_keys() -> None:
    service = TenantLLMService()
    policy = await service._build_model_policy_from_configs(
        "byo",
        [
            SimpleNamespace(
                key_source="tenant",
                provider="openai",
                encrypted_api_key=None,
                allowed_models=["openai/gpt-5.4-mini", "openai/text-embedding-3-small"],
                model_preferences=None,
            )
        ],
    )

    assert policy.configured_providers == frozenset()
    assert policy.allowed_models == frozenset()


async def test_build_model_policy_requires_explicit_allowed_models() -> None:
    service = TenantLLMService()
    policy = await service._build_model_policy_from_configs(
        "byo",
        [
            SimpleNamespace(
                key_source="tenant",
                provider="openai",
                encrypted_api_key="encrypted-openai",
                allowed_models=[],
                model_preferences=None,
            )
        ],
    )

    assert policy.configured_providers == frozenset({"openai"})
    assert policy.allowed_models == frozenset()
    with pytest.raises(ValueError, match="at least one chat model"):
        service._validate_byo_policy_ready(policy)


async def test_build_model_policy_rejects_non_list_allowed_models() -> None:
    service = TenantLLMService()

    with pytest.raises(ValueError, match="allowed_models"):
        await service._build_model_policy_from_configs(
            "byo",
            [
                SimpleNamespace(
                    key_source="tenant",
                    provider="openai",
                    encrypted_api_key="encrypted-openai",
                    allowed_models=(),
                    model_preferences=None,
                )
            ],
        )


def test_validate_byo_policy_ready_rejects_embedding_only_policy() -> None:
    service = TenantLLMService()

    with pytest.raises(ValueError, match="at least one chat model"):
        service._validate_byo_policy_ready(_byo_policy(allowed={"openai/text-embedding-3-small"}))


def test_validate_byo_policy_ready_rejects_disabled_embedding_models() -> None:
    service = TenantLLMService()

    with pytest.raises(ValueError, match="supported embedding model"):
        service._validate_byo_policy_ready(
            _byo_policy(
                allowed={"openai/gpt-5.4-mini"},
                enabled_embedding_models=set(),
            )
        )


def test_validate_byo_policy_ready_accepts_chat_with_separate_embedding_policy() -> None:
    service = TenantLLMService()

    service._validate_byo_policy_ready(_byo_policy(allowed={"openai/gpt-5.4-mini"}))


def test_openrouter_byo_model_options_include_curated_chat_models() -> None:
    models = get_supported_byo_model_ids("openrouter")

    assert "openrouter/openai/gpt-5.4-nano" in models
    assert "openrouter/openai/text-embedding-3-small" in models
    assert "openai/chat-latest" not in models
    assert "openai/text-embedding-3-small" not in models


async def test_byo_policy_reads_tool_incompatible_models_but_keeps_them_disabled(register_model_specs) -> None:
    discovered_id = _install_catalog_discovered_model(register_model_specs, supports_tools=False)

    policy = await TenantLLMService()._build_model_policy_from_configs(
        "byo",
        [
            SimpleNamespace(
                key_source="tenant",
                provider="openrouter",
                encrypted_api_key=b"encrypted",
                allowed_models=[discovered_id],
                model_preferences=None,
            )
        ],
    )

    assert discovered_id in policy.allowed_models
    assert policy.is_model_enabled(discovered_id) is False


async def test_catalog_discovered_model_requires_byo_policy(register_model_specs) -> None:
    discovered_id = _install_catalog_discovered_model(register_model_specs, supports_tools=True)
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=TenantModelPolicy("platform", SUPPORTED_PROVIDER_IDS, frozenset())
    )

    with pytest.raises(TenantModelPolicyError, match="disabled"):
        await service.resolve_model("tenant-a", discovered_id, allow_fallback=False)

    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={discovered_id}))
    resolved = await service.resolve_model("tenant-a", discovered_id, allow_fallback=False)

    assert resolved.model == discovered_id


def test_validate_byo_policy_ready_accepts_openrouter_embedding_policy() -> None:
    service = TenantLLMService()

    service._validate_byo_policy_ready(
        _byo_policy(
            allowed={"openrouter/openai/gpt-5.4-nano"},
            enabled_embedding_models={"openrouter/openai/text-embedding-3-small"},
        )
    )


def test_validate_byo_policy_ready_accepts_openrouter_chat_with_openai_provider() -> None:
    service = TenantLLMService()

    service._validate_byo_policy_ready(_byo_policy(allowed={"openrouter/openai/gpt-5.4-nano", "openai/gpt-5.4-mini"}))


async def test_build_model_policy_accepts_openrouter_provider() -> None:
    service = TenantLLMService()

    policy = await service._build_model_policy_from_configs(
        "byo",
        [
            SimpleNamespace(
                key_source="tenant",
                provider="openrouter",
                encrypted_api_key="encrypted-openrouter",
                allowed_models=["openrouter/openai/gpt-5.4-nano"],
                model_preferences=None,
            ),
            SimpleNamespace(
                key_source="tenant",
                provider="openai",
                encrypted_api_key="encrypted-openai",
                allowed_models=[],
                model_preferences=None,
            ),
        ],
    )

    assert policy.configured_providers == frozenset({"openrouter", "openai"})
    assert policy.allowed_models == frozenset({"openrouter/openai/gpt-5.4-nano"})


def test_openrouter_litellm_params_are_env_driven(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENROUTER_API_BASE", "https://openrouter.example/v1")
    monkeypatch.setenv("OR_SITE_URL", "https://contoso.example")
    monkeypatch.setenv("OR_APP_NAME", "Contoso Test")

    assert openrouter_litellm_params("sk-or-test") == {
        "api_key": "sk-or-test",
        "base_url": "https://openrouter.example/v1",
        "extra_headers": {
            "HTTP-Referer": "https://contoso.example",
            "X-OpenRouter-Title": "Contoso Test",
        },
    }


def test_openrouter_litellm_params_omits_missing_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENROUTER_API_BASE", raising=False)
    monkeypatch.delenv("OR_SITE_URL", raising=False)
    monkeypatch.delenv("OR_APP_NAME", raising=False)

    assert openrouter_litellm_params(None) == {}


def test_validate_byo_policy_ready_rejects_when_availability_disables_only_chat_model() -> None:
    service = TenantLLMService()
    policy = TenantModelPolicy(
        mode="byo",
        configured_providers=frozenset({"anthropic", "openai"}),
        allowed_models=frozenset({"anthropic/claude-haiku-4-5-20251001"}),
        disabled_models=frozenset({"anthropic/claude-haiku-4-5-20251001"}),
    )

    with pytest.raises(ValueError, match="at least one chat model"):
        service._validate_byo_policy_ready(policy)


def test_xai_byo_model_options_include_current_grok_models() -> None:
    models = get_supported_byo_model_ids("xai")

    assert "xai/grok-4.3" in models
    assert "xai/grok-4.20" in models
    assert "xai/grok-4.20-0309-reasoning" in models
    assert "xai/grok-4.20-non-reasoning" in models
    assert "xai/grok-4.20-0309-non-reasoning" in models
    assert "xai/grok-4.20-multi-agent" in models
    assert "xai/grok-4.20-multi-agent-0309" in models


def test_bedrock_byo_model_options_include_supported_catalog() -> None:
    models = get_supported_byo_model_ids("bedrock")

    assert "bedrock/anthropic.claude-sonnet-5-5" in models
    assert "bedrock/amazon.titan-embed-text-v2:0" in models
    assert "bedrock/amazon.nova-pro-v1:0" not in models


def test_validate_byo_policy_ready_accepts_bedrock_chat_with_openai_embedding() -> None:
    service = TenantLLMService()

    policy = TenantModelPolicy(
        mode="byo",
        configured_providers=frozenset({"bedrock", "openai"}),
        allowed_models=frozenset(
            {
                "bedrock/anthropic.claude-sonnet-5-5",
            }
        ),
    )

    service._validate_byo_policy_ready(policy)


def test_validate_model_list_accepts_supported_discovered_bedrock_model_ids_only_for_bedrock() -> None:
    service = TenantLLMService()
    unsupported_discovered_model = "bedrock/amazon.nova-pro-v1:0"
    static_model = "bedrock/anthropic.claude-sonnet-5-5"

    with pytest.raises(ValueError, match="Unsupported model"):
        service._validate_model_list(
            [unsupported_discovered_model],
            "bedrock",
            additional_supported_model_ids={unsupported_discovered_model},
        )

    with pytest.raises(ValueError, match="Unsupported model"):
        service._validate_model_list([unsupported_discovered_model], "bedrock")

    with pytest.raises(ValueError, match="Unsupported model"):
        service._validate_model_list([static_model], "bedrock")

    assert service._validate_model_list(
        [static_model],
        "bedrock",
        additional_supported_model_ids={static_model},
    ) == [static_model]

    with pytest.raises(ValueError, match="Unsupported model"):
        service._validate_model_list(
            [unsupported_discovered_model],
            "openai",
            additional_supported_model_ids={unsupported_discovered_model},
        )


async def test_build_model_policy_accepts_persisted_bedrock_discovered_model_ids() -> None:
    service = TenantLLMService()
    discovered_model = "bedrock/anthropic.claude-sonnet-5-5"

    policy = await service._build_model_policy_from_configs(
        "byo",
        [
            SimpleNamespace(
                key_source="tenant",
                encrypted_api_key="encrypted-bedrock",
                provider="bedrock",
                allowed_models=[discovered_model],
                model_preferences={BEDROCK_DISCOVERED_MODEL_IDS_KEY: [discovered_model]},
            )
        ],
    )

    assert policy.configured_providers == frozenset({"bedrock"})
    assert policy.allowed_models == frozenset({discovered_model})


async def test_build_model_policy_preserves_retired_bedrock_discovered_model_ids() -> None:
    service = TenantLLMService()
    discovered_model = "bedrock/amazon.nova-pro-v1:0"

    policy = await service._build_model_policy_from_configs(
        "byo",
        [
            SimpleNamespace(
                key_source="tenant",
                encrypted_api_key="encrypted-bedrock",
                provider="bedrock",
                allowed_models=[discovered_model],
                model_preferences={BEDROCK_DISCOVERED_MODEL_IDS_KEY: [discovered_model]},
            )
        ],
    )

    assert policy.allowed_models == frozenset({discovered_model})


async def test_resolve_model_accepts_supported_bedrock_vision_model_for_vision_request() -> None:
    service = TenantLLMService()
    discovered_model = "bedrock/anthropic.claude-sonnet-5-5"
    service.get_model_policy = AsyncMock(
        return_value=TenantModelPolicy(
            mode="byo",
            configured_providers=frozenset({"bedrock"}),
            allowed_models=frozenset({discovered_model}),
        )
    )

    resolved = await service.resolve_model(
        "tenant-a",
        discovered_model,
        allow_fallback=False,
        require_vision=True,
    )

    assert resolved.model == discovered_model


async def test_get_model_policy_ignores_external_api_key_configs() -> None:
    service = TenantLLMService()
    service.platform_credentialed_providers = AsyncMock(return_value=frozenset())
    service._load_model_policy_inputs = AsyncMock(
        return_value=(
            SimpleNamespace(
                mode="platform",
                disabled_providers=frozenset(),
                enabled_models=frozenset(),
                disabled_models=frozenset(),
                enabled_embedding_models=frozenset(SUPPORTED_EMBEDDING_MODEL_IDS),
            ),
            [
                SimpleNamespace(
                    key_source="tenant",
                    provider="perplexity",
                    encrypted_api_key="encrypted-perplexity",
                    allowed_models=[],
                    model_preferences=None,
                )
            ],
            helper_assignments(None),
            None,
            None,
            (),
            None,
        )
    )

    policy = await service.get_model_policy("tenant-a")

    assert policy.configured_providers == frozenset()
    assert policy.allowed_models == frozenset()


async def test_get_model_policy_ignores_dormant_byo_config_in_platform_mode() -> None:
    service = TenantLLMService()
    service.platform_credentialed_providers = AsyncMock(return_value=frozenset())
    service._load_model_policy_inputs = AsyncMock(
        return_value=(
            SimpleNamespace(
                mode="platform",
                disabled_providers=frozenset(),
                enabled_models=frozenset({"openai/gpt-5.4-mini"}),
                disabled_models=frozenset(),
                enabled_embedding_models=frozenset(SUPPORTED_EMBEDDING_MODEL_IDS),
            ),
            [
                SimpleNamespace(
                    key_source="tenant",
                    provider="openai",
                    encrypted_api_key="encrypted-openai",
                    allowed_models=["openai/gpt-5.4-mini-2026-03-17"],
                    model_preferences=None,
                )
            ],
            helper_assignments(None),
            None,
            None,
            (),
            None,
        )
    )

    policy = await service.get_model_policy("tenant-a")

    assert policy.mode == "platform"
    assert policy.configured_providers == frozenset()
    assert policy.allowed_models == frozenset()


async def test_get_model_policy_keeps_embedding_availability_separate_from_legacy_disabled_models(
    monkeypatch,
) -> None:
    use_platform_provider_keys(monkeypatch, "OPENAI_API_KEY")
    embedding_model = "openai/text-embedding-3-large"
    service = TenantLLMService()
    service._load_model_policy_inputs = AsyncMock(
        return_value=(
            SimpleNamespace(
                mode="platform",
                disabled_providers=frozenset(),
                enabled_models=frozenset(get_default_enabled_model_ids()),
                disabled_models=frozenset({embedding_model}),
                enabled_embedding_models=frozenset(SUPPORTED_EMBEDDING_MODEL_IDS),
            ),
            [],
            helper_assignments(None),
            None,
            None,
            (),
            None,
        )
    )

    policy = await service.get_model_policy("tenant-a")

    assert policy.disabled_models == frozenset({embedding_model})
    assert policy.is_model_enabled(embedding_model) is True


async def test_tenant_uses_custom_keys_reads_current_mode() -> None:
    service = TenantLLMService()
    service.get_llm_key_mode = AsyncMock(side_effect=["platform", "byo"])

    assert await service._tenant_uses_custom_keys("tenant-a") is False
    assert await service._tenant_uses_custom_keys("tenant-a") is True
    assert service.get_llm_key_mode.await_count == 2


async def test_environment_key_source_with_one_key_treats_other_providers_as_absent(monkeypatch) -> None:
    """A quickstart with one provider key and no AWS credentials: the rest are absent, never an outage."""
    from botocore.exceptions import NoCredentialsError

    from agentflow_core.llm.providers import secrets_manager as secrets_module

    for name in secrets_module._PLATFORM_PROVIDER_API_KEY_ENV_NAMES.values():
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-anthropic-key")
    monkeypatch.setattr(secrets_module.settings, "PLATFORM_LLM_API_KEY_SOURCE", "environment")
    monkeypatch.setattr(model_settings, "platform_aws_credentials_available", lambda _region: False)
    secret_lookups: list[str] = []

    class NoAwsCredentialsClient:
        def get_secret_value(self, *, SecretId):
            secret_lookups.append(SecretId)
            raise NoCredentialsError()

    service = TenantLLMService()
    service.secrets_manager.client = NoAwsCredentialsClient()

    assert await service.platform_credentialed_providers() == frozenset({"anthropic"})
    assert secret_lookups == []
