from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.llm.model_registry import get_model_provider
from framework.services.tenant_llm_service import (
    TenantLLMService,
    TenantModelPolicy,
    TenantModelPolicyError,
    get_supported_byo_model_ids,
)


def _byo_policy(*, allowed: set[str], defaults: dict[str, str] | None = None) -> TenantModelPolicy:
    return TenantModelPolicy(
        mode="byo",
        configured_providers=frozenset(
            provider for model in allowed if (provider := get_model_provider(model, default=""))
        ),
        allowed_models=frozenset(allowed),
        default_models=defaults or {},
    )


@pytest.mark.asyncio
async def test_resolve_model_allows_explicit_byo_model() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=_byo_policy(
            allowed={"anthropic/claude-haiku-4-5-20251101"},
            defaults={"chat": "anthropic/claude-haiku-4-5-20251101"},
        )
    )

    resolved = await service.resolve_model(
        "tenant-a",
        "anthropic/claude-haiku-4-5-20251101",
        use_case="chat",
        allow_fallback=False,
    )

    assert resolved.model == "anthropic/claude-haiku-4-5-20251101"
    assert resolved.was_remapped is False


@pytest.mark.asyncio
async def test_resolve_model_blocks_disallowed_explicit_model() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=_byo_policy(
            allowed={"anthropic/claude-haiku-4-5-20251101"},
            defaults={"chat": "anthropic/claude-haiku-4-5-20251101"},
        )
    )

    with pytest.raises(TenantModelPolicyError):
        await service.resolve_model(
            "tenant-a",
            "openai/gpt-5.4",
            use_case="chat",
            allow_fallback=False,
        )


@pytest.mark.asyncio
async def test_resolve_model_remaps_default_chat_to_allowed_byo_model() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=_byo_policy(
            allowed={"gemini/gemini-2.5-flash"},
            defaults={"chat": "gemini/gemini-2.5-flash"},
        )
    )

    resolved = await service.resolve_model(
        "tenant-a",
        "openai/gpt-5.4",
        use_case="chat",
    )

    assert resolved.model == "gemini/gemini-2.5-flash"
    assert resolved.was_remapped is True


@pytest.mark.asyncio
async def test_resolve_model_does_not_remap_embedding_to_chat_model() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=_byo_policy(
            allowed={"anthropic/claude-haiku-4-5-20251101"},
            defaults={"chat": "anthropic/claude-haiku-4-5-20251101"},
        )
    )

    with pytest.raises(TenantModelPolicyError):
        await service.resolve_model(
            "tenant-a",
            "openai/text-embedding-3-small",
            use_case="embedding",
        )


def test_normalize_default_models_rejects_provider_locked_chat_model() -> None:
    with pytest.raises(ValueError, match="provider-locked"):
        TenantLLMService._normalize_default_models(
            {"embedding": "anthropic/claude-haiku-4-5-20251101"},
            {"anthropic/claude-haiku-4-5-20251101"},
        )


def test_normalize_default_models_allows_provider_locked_embedding_model() -> None:
    defaults = TenantLLMService._normalize_default_models(
        {"embedding": "openai/text-embedding-3-small"},
        {"openai/text-embedding-3-small"},
    )

    assert defaults == {"embedding": "openai/text-embedding-3-small"}


def test_normalize_model_list_rejects_old_google_gemini_model_ids() -> None:
    with pytest.raises(ValueError, match="Unsupported model"):
        TenantLLMService._normalize_model_list(["google/gemini-2.5-flash"], "google")


def test_xai_byo_model_options_include_current_grok_models() -> None:
    models = get_supported_byo_model_ids("xai")

    assert "xai/grok-4.3" in models
    assert "xai/grok-4.20" in models
    assert "xai/grok-4.20-0309-reasoning" in models
    assert "xai/grok-4.20-non-reasoning" in models
    assert "xai/grok-4.20-0309-non-reasoning" in models
    assert "xai/grok-4.20-multi-agent" in models
    assert "xai/grok-4.20-multi-agent-0309" in models


@pytest.mark.asyncio
async def test_get_model_policy_picks_default_chat_model_deterministically() -> None:
    """Regression: provider-matching default selection must be deterministic.

    With multiple OpenAI models in the BYO allowlist, ``get_model_policy``
    previously iterated a ``set`` to pick the first model whose provider matched
    the platform default's provider. Set iteration order varies across process
    restarts (PYTHONHASHSEED), so the auto-assigned default for ``chat`` could
    flip between workers. Sorting before selection makes the choice stable.
    """
    allowed_openai_models = [
        "openai/gpt-5.4",
        "openai/gpt-5.4-mini",
        "openai/gpt-5.4-nano",
    ]
    config = SimpleNamespace(
        key_source="tenant",
        provider="openai",
        allowed_models=allowed_openai_models,
        default_models={},
        model_preferences=None,
    )

    chosen_chat_defaults: set[str] = set()
    for _ in range(5):
        service = TenantLLMService()
        service.get_llm_key_mode = AsyncMock(return_value="byo")
        service.get_tenant_configurations = AsyncMock(return_value=[config])

        policy = await service.get_model_policy("tenant-a")
        chosen_chat_defaults.add(policy.default_models["chat"])

    assert len(chosen_chat_defaults) == 1, (
        f"default 'chat' model selection is non-deterministic: {chosen_chat_defaults}"
    )
    assert chosen_chat_defaults == {min(allowed_openai_models)}


@pytest.mark.asyncio
async def test_get_model_policy_ignores_external_api_key_configs() -> None:
    service = TenantLLMService()
    service.get_llm_key_mode = AsyncMock(return_value="platform")
    service.get_tenant_configurations = AsyncMock(
        return_value=[
            SimpleNamespace(
                key_source="tenant",
                provider="perplexity",
                allowed_models=[],
                default_models={},
                model_preferences=None,
            )
        ]
    )

    policy = await service.get_model_policy("tenant-a")

    assert policy.configured_providers == frozenset()
    assert policy.allowed_models == frozenset()
    assert policy.default_models == {}
