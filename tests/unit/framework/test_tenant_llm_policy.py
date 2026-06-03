from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.llm.model_registry import get_model_provider
from framework.services.tenant_llm_service import (
    BEDROCK_DISCOVERED_MODEL_IDS_KEY,
    BEDROCK_DISCOVERED_VISION_MODEL_IDS_KEY,
    TenantLLMService,
    TenantModelPolicy,
    TenantModelPolicyError,
    get_supported_byo_model_ids,
)


def _byo_policy(*, allowed: set[str]) -> TenantModelPolicy:
    return TenantModelPolicy(
        mode="byo",
        configured_providers=frozenset(
            provider for model in allowed if (provider := get_model_provider(model, default=""))
        ),
        allowed_models=frozenset(allowed),
    )


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_resolve_model_blocks_disallowed_explicit_model() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={"anthropic/claude-haiku-4-5-20251001"}))

    with pytest.raises(TenantModelPolicyError):
        await service.resolve_model(
            "tenant-a",
            "openai/gpt-5.4",
            allow_fallback=False,
        )


@pytest.mark.asyncio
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


@pytest.mark.asyncio
async def test_resolve_model_remaps_default_chat_to_allowed_byo_model() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={"gemini/gemini-2.5-flash"}))

    resolved = await service.resolve_model("tenant-a", "openai/gpt-5.4")

    assert resolved.model == "gemini/gemini-2.5-flash"
    assert resolved.was_remapped is True


@pytest.mark.asyncio
async def test_resolve_model_fallback_uses_display_order_for_chat_models() -> None:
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

    assert resolved.model == "anthropic/claude-opus-4-8"
    assert resolved.was_remapped is True


@pytest.mark.asyncio
async def test_resolve_model_does_not_remap_embedding_to_chat_model() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={"anthropic/claude-haiku-4-5-20251001"}))

    with pytest.raises(TenantModelPolicyError, match="no allowed embedding model"):
        await service.resolve_model("tenant-a", "openai/text-embedding-3-small")


def test_validate_model_list_rejects_old_google_gemini_model_ids() -> None:
    with pytest.raises(ValueError, match="Unsupported model"):
        TenantLLMService._validate_model_list(["google/gemini-2.5-flash"], "google")


def test_validate_model_list_rejects_whitespace_repair() -> None:
    with pytest.raises(ValueError, match="leading or trailing whitespace"):
        TenantLLMService._validate_model_list([" openai/gpt-5.4-mini "], "openai")


def test_validate_model_list_rejects_duplicates() -> None:
    with pytest.raises(ValueError, match="Duplicate BYO model id"):
        TenantLLMService._validate_model_list(["openai/gpt-5.4-mini", "openai/gpt-5.4-mini"], "openai")


def test_validate_byo_policy_ready_rejects_no_configured_providers() -> None:
    service = TenantLLMService()
    policy = TenantModelPolicy(
        mode="byo",
        configured_providers=frozenset(),
        allowed_models=frozenset(),
    )

    with pytest.raises(ValueError, match="at least one tenant LLM provider key"):
        service._validate_byo_policy_ready(policy)


def test_build_model_policy_ignores_configs_without_encrypted_keys() -> None:
    service = TenantLLMService()
    policy = service._build_model_policy_from_configs(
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


def test_build_model_policy_requires_explicit_allowed_models() -> None:
    service = TenantLLMService()
    policy = service._build_model_policy_from_configs(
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


def test_build_model_policy_rejects_non_list_allowed_models() -> None:
    service = TenantLLMService()

    with pytest.raises(ValueError, match="allowed_models"):
        service._build_model_policy_from_configs(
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


def test_validate_byo_policy_ready_rejects_missing_openai_embedding_model() -> None:
    service = TenantLLMService()

    with pytest.raises(ValueError, match="OpenAI embedding model"):
        service._validate_byo_policy_ready(_byo_policy(allowed={"openai/gpt-5.4-mini"}))


def test_validate_byo_policy_ready_accepts_chat_and_openai_embedding_models() -> None:
    service = TenantLLMService()

    service._validate_byo_policy_ready(_byo_policy(allowed={"openai/gpt-5.4-mini", "openai/text-embedding-3-small"}))


def test_xai_byo_model_options_include_current_grok_models() -> None:
    models = get_supported_byo_model_ids("xai")

    assert "xai/grok-4.3" in models
    assert "xai/grok-4.20" in models
    assert "xai/grok-4.20-0309-reasoning" in models
    assert "xai/grok-4.20-non-reasoning" in models
    assert "xai/grok-4.20-0309-non-reasoning" in models
    assert "xai/grok-4.20-multi-agent" in models
    assert "xai/grok-4.20-multi-agent-0309" in models


def test_bedrock_byo_model_options_require_discovery() -> None:
    models = get_supported_byo_model_ids("bedrock")

    assert models == []


def test_validate_byo_policy_ready_accepts_bedrock_chat_with_openai_embedding() -> None:
    service = TenantLLMService()

    policy = TenantModelPolicy(
        mode="byo",
        configured_providers=frozenset({"bedrock", "openai"}),
        allowed_models=frozenset(
            {
                "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
                "openai/text-embedding-3-small",
            }
        ),
    )

    service._validate_byo_policy_ready(policy)


def test_validate_model_list_accepts_priced_discovered_bedrock_model_ids_only_for_bedrock() -> None:
    service = TenantLLMService()
    unpriced_discovered_model = "bedrock/amazon.nova-pro-v1:0"
    static_model = "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"

    with pytest.raises(ValueError, match="does not have configured pricing"):
        service._validate_model_list(
            [unpriced_discovered_model],
            "bedrock",
            additional_supported_model_ids={unpriced_discovered_model},
        )

    with pytest.raises(ValueError, match="Unsupported model"):
        service._validate_model_list([unpriced_discovered_model], "bedrock")

    with pytest.raises(ValueError, match="Unsupported model"):
        service._validate_model_list([static_model], "bedrock")

    assert service._validate_model_list(
        [static_model],
        "bedrock",
        additional_supported_model_ids={static_model},
    ) == [static_model]

    with pytest.raises(ValueError, match="Unsupported model"):
        service._validate_model_list(
            [unpriced_discovered_model],
            "openai",
            additional_supported_model_ids={unpriced_discovered_model},
        )


def test_build_model_policy_accepts_persisted_bedrock_discovered_model_ids() -> None:
    service = TenantLLMService()
    discovered_model = "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"

    policy = service._build_model_policy_from_configs(
        "byo",
        [
            SimpleNamespace(
                key_source="tenant",
                encrypted_api_key="encrypted-bedrock",
                provider="bedrock",
                allowed_models=[discovered_model],
                model_preferences={
                    BEDROCK_DISCOVERED_MODEL_IDS_KEY: [discovered_model],
                    BEDROCK_DISCOVERED_VISION_MODEL_IDS_KEY: [discovered_model],
                },
            )
        ],
    )

    assert policy.configured_providers == frozenset({"bedrock"})
    assert policy.allowed_models == frozenset({discovered_model})
    assert policy.vision_models == frozenset({discovered_model})


def test_build_model_policy_rejects_unpriced_bedrock_discovered_model_ids() -> None:
    service = TenantLLMService()
    discovered_model = "bedrock/amazon.nova-pro-v1:0"

    with pytest.raises(ValueError, match="does not have configured pricing"):
        service._build_model_policy_from_configs(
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


@pytest.mark.asyncio
async def test_resolve_model_accepts_persisted_bedrock_vision_model_for_vision_request() -> None:
    service = TenantLLMService()
    discovered_model = "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"
    service.get_model_policy = AsyncMock(
        return_value=TenantModelPolicy(
            mode="byo",
            configured_providers=frozenset({"bedrock"}),
            allowed_models=frozenset({discovered_model}),
            vision_models=frozenset({discovered_model}),
        )
    )

    resolved = await service.resolve_model(
        "tenant-a",
        discovered_model,
        allow_fallback=False,
        require_vision=True,
    )

    assert resolved.model == discovered_model


@pytest.mark.asyncio
async def test_get_model_policy_ignores_external_api_key_configs() -> None:
    service = TenantLLMService()
    service.get_llm_key_mode = AsyncMock(return_value="platform")
    service.get_tenant_configurations = AsyncMock(
        return_value=[
            SimpleNamespace(
                key_source="tenant",
                provider="perplexity",
                encrypted_api_key="encrypted-perplexity",
                allowed_models=[],
                model_preferences=None,
            )
        ]
    )

    policy = await service.get_model_policy("tenant-a")

    assert policy.configured_providers == frozenset()
    assert policy.allowed_models == frozenset()
