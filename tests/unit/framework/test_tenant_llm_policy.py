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
            allowed={"anthropic/claude-haiku-4-5-20251001"},
            defaults={"chat": "anthropic/claude-haiku-4-5-20251001"},
        )
    )

    resolved = await service.resolve_model(
        "tenant-a",
        "anthropic/claude-haiku-4-5-20251001",
        use_case="chat",
        allow_fallback=False,
    )

    assert resolved.model == "anthropic/claude-haiku-4-5-20251001"
    assert resolved.was_remapped is False


@pytest.mark.asyncio
async def test_resolve_model_blocks_disallowed_explicit_model() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=_byo_policy(
            allowed={"anthropic/claude-haiku-4-5-20251001"},
            defaults={"chat": "anthropic/claude-haiku-4-5-20251001"},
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
async def test_resolve_model_rejects_whitespace_repaired_model_id() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=_byo_policy(
            allowed={"openai/gpt-5.4"},
            defaults={"chat": "openai/gpt-5.4"},
        )
    )

    with pytest.raises(TenantModelPolicyError, match="leading or trailing whitespace"):
        await service.resolve_model(
            "tenant-a",
            " openai/gpt-5.4 ",
            use_case="chat",
            allow_fallback=False,
        )

    service.get_model_policy.assert_not_awaited()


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

    resolved = await service.resolve_model(
        "tenant-a",
        "openai/gpt-5.4",
        use_case="chat",
    )

    assert resolved.model == "anthropic/claude-opus-4-8"
    assert resolved.was_remapped is True


@pytest.mark.asyncio
async def test_resolve_model_does_not_remap_embedding_to_chat_model() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=_byo_policy(
            allowed={"anthropic/claude-haiku-4-5-20251001"},
            defaults={"chat": "anthropic/claude-haiku-4-5-20251001"},
        )
    )

    with pytest.raises(TenantModelPolicyError):
        await service.resolve_model(
            "tenant-a",
            "openai/text-embedding-3-small",
            use_case="embedding",
        )


def test_validate_default_models_rejects_non_embedding_model_for_embedding_use_case() -> None:
    with pytest.raises(ValueError, match="not valid for use case"):
        TenantLLMService._validate_default_models(
            {"embedding": "anthropic/claude-haiku-4-5-20251001"},
            {"anthropic/claude-haiku-4-5-20251001"},
        )


def test_validate_default_models_allows_provider_locked_embedding_model() -> None:
    defaults = TenantLLMService._validate_default_models(
        {"embedding": "openai/text-embedding-3-small"},
        {"openai/text-embedding-3-small"},
    )

    assert defaults == {"embedding": "openai/text-embedding-3-small"}


def test_validate_default_models_rejects_openai_chat_model_for_embedding_use_case() -> None:
    with pytest.raises(ValueError, match="not valid for use case"):
        TenantLLMService._validate_default_models(
            {"embedding": "openai/gpt-5.4-mini"},
            {"openai/gpt-5.4-mini"},
        )


def test_build_model_policy_never_assigns_embedding_model_to_chat_defaults() -> None:
    service = TenantLLMService()

    policy = service._build_model_policy_from_configs(
        "byo",
        [
            SimpleNamespace(
                key_source="tenant",
                provider="anthropic",
                encrypted_api_key="encrypted-anthropic",
                allowed_models=["anthropic/claude-haiku-4-5-20251001"],
                default_models={},
                model_preferences=None,
            ),
            SimpleNamespace(
                key_source="tenant",
                provider="openai",
                encrypted_api_key="encrypted-openai",
                allowed_models=["openai/text-embedding-3-small"],
                default_models={},
                model_preferences=None,
            ),
        ],
    )

    assert policy.default_models["chat"] == "anthropic/claude-haiku-4-5-20251001"
    assert policy.default_models["embedding"] == "openai/text-embedding-3-small"


def test_validate_model_list_rejects_old_google_gemini_model_ids() -> None:
    with pytest.raises(ValueError, match="Unsupported model"):
        TenantLLMService._validate_model_list(["google/gemini-2.5-flash"], "google")


def test_validate_model_list_rejects_whitespace_repair() -> None:
    with pytest.raises(ValueError, match="leading or trailing whitespace"):
        TenantLLMService._validate_model_list([" openai/gpt-5.4-mini "], "openai")


def test_validate_model_list_rejects_duplicates() -> None:
    with pytest.raises(ValueError, match="Duplicate BYO model id"):
        TenantLLMService._validate_model_list(["openai/gpt-5.4-mini", "openai/gpt-5.4-mini"], "openai")


def test_validate_default_models_rejects_unknown_use_case() -> None:
    with pytest.raises(ValueError, match="Unsupported default model use case"):
        TenantLLMService._validate_default_models(
            {"unknown": "openai/gpt-5.4-mini"},
            {"openai/gpt-5.4-mini"},
        )


def test_validate_default_models_rejects_whitespace_repair() -> None:
    with pytest.raises(ValueError, match="leading or trailing whitespace"):
        TenantLLMService._validate_default_models(
            {"chat": " openai/gpt-5.4-mini "},
            {"openai/gpt-5.4-mini"},
        )


def test_validate_byo_policy_ready_rejects_no_configured_providers() -> None:
    service = TenantLLMService()
    policy = TenantModelPolicy(
        mode="byo",
        configured_providers=frozenset(),
        allowed_models=frozenset(),
        default_models={},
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
                default_models={"chat": "openai/gpt-5.4-mini"},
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
                default_models={},
                model_preferences=None,
            )
        ],
    )

    assert policy.configured_providers == frozenset({"openai"})
    assert policy.allowed_models == frozenset()
    assert policy.default_models == {}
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
                    default_models={},
                    model_preferences=None,
                )
            ],
        )


def test_build_model_policy_rejects_non_mapping_default_models() -> None:
    service = TenantLLMService()

    with pytest.raises(ValueError, match="default_models"):
        service._build_model_policy_from_configs(
            "byo",
            [
                SimpleNamespace(
                    key_source="tenant",
                    provider="openai",
                    encrypted_api_key="encrypted-openai",
                    allowed_models=[],
                    default_models=[],
                    model_preferences=None,
                )
            ],
        )


def test_validate_default_models_rejects_defaults_without_allowed_models() -> None:
    with pytest.raises(ValueError, match="must also be in allowed_models"):
        TenantLLMService._validate_default_models({"chat": "openai/gpt-5.4-mini"}, set())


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


@pytest.mark.asyncio
async def test_get_model_policy_picks_default_chat_model_deterministically() -> None:
    """Regression: provider-matching default selection must be deterministic and current.

    With multiple OpenAI models in the BYO allowlist, ``get_model_policy``
    previously iterated a ``set`` to pick the first model whose provider matched
    the platform default's provider. Set iteration order varies across process
    restarts (PYTHONHASHSEED), so the auto-assigned default for ``chat`` could
    flip between workers. Selector ordering before selection makes the choice
    stable and consistent with the UI's newest-first model list.
    """
    allowed_openai_models = [
        "openai/gpt-5.4",
        "openai/gpt-5.4-mini",
        "openai/gpt-5.4-nano",
    ]
    config = SimpleNamespace(
        key_source="tenant",
        provider="openai",
        encrypted_api_key="encrypted-openai",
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
    assert chosen_chat_defaults == {"openai/gpt-5.4-mini"}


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
                default_models={},
                model_preferences=None,
            )
        ]
    )

    policy = await service.get_model_policy("tenant-a")

    assert policy.configured_providers == frozenset()
    assert policy.allowed_models == frozenset()
    assert policy.default_models == {}
