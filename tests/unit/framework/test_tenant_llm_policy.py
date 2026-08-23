from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from framework.llm.helper_models import AgentFlowLLMHelper, default_agentflow_helper_models
from framework.llm.model_registry import (
    ModelSpec,
    clear_spec_overrides,
    get_default_enabled_model_ids,
    get_model_provider,
    get_model_spec,
    get_supported_model_ids,
    is_agentflow_model_catalog_id,
    set_catalog_model_specs,
)
from framework.services.tenant_llm_service import (
    BEDROCK_DISCOVERED_MODEL_IDS_KEY,
    SUPPORTED_EMBEDDING_MODEL_IDS,
    TenantLLMService,
    TenantModelPolicy,
    TenantModelPolicyError,
    get_available_guardrail_model_ids,
    get_supported_byo_model_ids,
    openrouter_litellm_params,
)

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
    "openrouter/nvidia/nemotron-3-nano-30b-a3b:free",
    "openrouter/openai/gpt-oss-safeguard-20b",
    "openrouter/poolside/laguna-s-2.1",
    "openrouter/qwen/qwen3-235b-a22b-thinking-2507",
    "openrouter/qwen/qwen3.7-max",
    "openrouter/thinkingmachines/inkling",
    "openrouter/z-ai/glm-5.2",
}


def test_agentflow_helper_defaults_are_catalog_models() -> None:
    assert set(default_agentflow_helper_models()) == {helper.value for helper in AgentFlowLLMHelper}
    assert all(get_model_spec(model) is not None for model in default_agentflow_helper_models().values())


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


def _install_catalog_discovered_model(*, supports_tools: bool = False, supports_json_schema: bool = False) -> str:
    set_catalog_model_specs(
        overrides={},
        discovered={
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
        },
        snapshot_id="test:discovered",
    )
    return _CATALOG_DISCOVERED_MODEL_ID


def _install_non_json_openai_model() -> str:
    model_id = "openai/example/non-json-model"
    set_catalog_model_specs(
        overrides={},
        discovered={
            model_id: ModelSpec(
                "Example Non-JSON Model",
                131072,
                "openai",
                cost_per_1k_tokens={"input": 0.001, "output": 0.002, "cached": 0.001, "cache_write": 0.001},
                supported_sampling_params=frozenset(),
                released_at="2026-07-05",
                catalog_source="openai",
            )
        },
        snapshot_id="test:non-json-discovered",
    )
    return model_id


def test_default_openrouter_selection_matches_the_curated_seed() -> None:
    default_openrouter_models = {
        model_id for model_id in get_default_enabled_model_ids() if model_id.startswith("openrouter/")
    }

    assert default_openrouter_models == _DEFAULT_OPENROUTER_MODEL_IDS


def test_guardrail_model_ids_use_enabled_strict_schema_chat_models() -> None:
    try:
        non_json_model = _install_non_json_openai_model()
        policy = TenantModelPolicy(
            mode="platform",
            configured_providers=frozenset({"openai"}),
            allowed_models=frozenset(),
            enabled_models=frozenset({non_json_model, "openai/gpt-5.4-mini"}),
        )

        assert get_available_guardrail_model_ids(policy) == {"openai/gpt-5.4-mini"}
    finally:
        clear_spec_overrides()


def test_guardrail_model_ids_include_enabled_models_without_tools() -> None:
    try:
        discovered_id = _install_catalog_discovered_model(supports_json_schema=True)
        platform_policy = TenantModelPolicy(
            mode="platform",
            configured_providers=frozenset(),
            allowed_models=frozenset(),
            enabled_models=frozenset({discovered_id}),
        )
        assert get_available_guardrail_model_ids(platform_policy) == {discovered_id}

        byo_policy = _byo_policy(allowed={discovered_id})
        assert get_available_guardrail_model_ids(byo_policy) == {discovered_id}

        disabled_policy = _byo_policy(allowed={discovered_id}, disabled_models={discovered_id})
        assert get_available_guardrail_model_ids(disabled_policy) == set()
    finally:
        clear_spec_overrides()


@pytest.mark.asyncio
async def test_resolve_model_keeps_tool_requirement_for_normal_json_schema_requests() -> None:
    try:
        discovered_id = _install_catalog_discovered_model(supports_json_schema=True)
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
    finally:
        clear_spec_overrides()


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
async def test_resolve_model_rejects_unsupported_platform_model_even_with_fallback() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=TenantModelPolicy(
            mode="platform",
            configured_providers=frozenset(),
            allowed_models=frozenset(),
        )
    )

    with pytest.raises(TenantModelPolicyError, match="Unsupported model"):
        await service.resolve_model("tenant-a", "openai/not-real")


@pytest.mark.asyncio
async def test_resolve_model_rejects_unqualified_platform_model_alias() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=TenantModelPolicy(
            mode="platform",
            configured_providers=frozenset(),
            allowed_models=frozenset(),
        )
    )

    with pytest.raises(TenantModelPolicyError, match="provider-qualified"):
        await service.resolve_model("tenant-a", "gpt-5.4", allow_fallback=False)


@pytest.mark.asyncio
async def test_resolve_model_runs_admin_enabled_discovered_platform_model() -> None:
    try:
        model_id = _install_catalog_discovered_model(supports_tools=True)
        service = TenantLLMService()
        service.get_model_policy = AsyncMock(
            return_value=TenantModelPolicy(
                mode="platform",
                configured_providers=frozenset(),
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
    finally:
        clear_spec_overrides()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["platform", "byo"])
async def test_resolve_model_rejects_tool_incompatible_chat_model_even_when_selected(mode: str) -> None:
    try:
        model_id = _install_catalog_discovered_model(supports_tools=False)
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
    finally:
        clear_spec_overrides()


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
async def test_resolve_model_uses_request_scoped_effective_policy() -> None:
    service = TenantLLMService()
    bedrock_model = "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"
    effective_policy = _byo_policy(allowed={bedrock_model})
    service.get_model_policy = AsyncMock(side_effect=AssertionError("persisted policy should not be reloaded"))

    resolved = await service.resolve_model(
        "xplor",
        "openai/gpt-5.4-mini",
        require_json_schema=True,
        effective_policy=effective_policy,
    )

    assert resolved.model == bedrock_model
    assert resolved.policy is effective_policy
    assert resolved.was_remapped is True
    service.get_model_policy.assert_not_awaited()


@pytest.mark.asyncio
async def test_resolve_model_fallback_requires_tool_capability() -> None:
    try:
        non_tool_model = _install_catalog_discovered_model()
        service = TenantLLMService()
        service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={non_tool_model, "openai/gpt-5.4"}))

        resolved = await service.resolve_model("tenant-a", non_tool_model, require_tools=True)

        assert resolved.model == "openai/gpt-5.4"
        assert resolved.was_remapped is True
    finally:
        clear_spec_overrides()


@pytest.mark.asyncio
async def test_resolve_model_rejects_policy_without_tool_capable_fallback() -> None:
    try:
        non_tool_model = _install_catalog_discovered_model()
        service = TenantLLMService()
        service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={non_tool_model}))

        with pytest.raises(TenantModelPolicyError, match="no allowed chat model with tool calling support"):
            await service.resolve_model("tenant-a", non_tool_model, require_tools=True)
    finally:
        clear_spec_overrides()


@pytest.mark.asyncio
async def test_resolve_model_fallback_requires_json_schema_capability() -> None:
    try:
        non_json_model = _install_non_json_openai_model()
        bedrock_model = "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"
        service = TenantLLMService()
        service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={non_json_model, bedrock_model}))

        resolved = await service.resolve_model(
            "tenant-a",
            non_json_model,
            require_json_schema=True,
        )

        assert resolved.model == bedrock_model
        assert resolved.was_remapped is True
    finally:
        clear_spec_overrides()


@pytest.mark.asyncio
async def test_resolve_model_rejects_policy_without_json_schema_fallback() -> None:
    try:
        non_json_model = _install_non_json_openai_model()
        service = TenantLLMService()
        service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={non_json_model}))

        with pytest.raises(TenantModelPolicyError, match="strict JSON-schema responses"):
            await service.resolve_model(
                "tenant-a",
                non_json_model,
                require_json_schema=True,
            )
    finally:
        clear_spec_overrides()


@pytest.mark.asyncio
async def test_resolve_model_enforces_json_schema_capability_without_tenant() -> None:
    try:
        non_json_model = _install_non_json_openai_model()

        with pytest.raises(TenantModelPolicyError, match="strict JSON-schema responses"):
            await TenantLLMService().resolve_model(
                None,
                non_json_model,
                require_json_schema=True,
            )
    finally:
        clear_spec_overrides()


@pytest.mark.asyncio
async def test_resolve_model_does_not_remap_embedding_to_chat_model() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={"anthropic/claude-haiku-4-5-20251001"}))

    with pytest.raises(TenantModelPolicyError, match="no allowed embedding model"):
        await service.resolve_model("tenant-a", "openai/text-embedding-3-small")


@pytest.mark.asyncio
async def test_resolve_model_blocks_disabled_platform_model_when_fallback_is_not_allowed() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=TenantModelPolicy(
            mode="platform",
            configured_providers=frozenset(),
            allowed_models=frozenset(),
            disabled_models=frozenset({"openai/gpt-5.4"}),
        )
    )

    with pytest.raises(TenantModelPolicyError, match="disabled"):
        await service.resolve_model("tenant-a", "openai/gpt-5.4", allow_fallback=False)


@pytest.mark.asyncio
async def test_resolve_model_remaps_disabled_platform_model_to_enabled_model() -> None:
    service = TenantLLMService()
    service.get_model_policy = AsyncMock(
        return_value=TenantModelPolicy(
            mode="platform",
            configured_providers=frozenset(),
            allowed_models=frozenset(),
            disabled_models=frozenset({"openai/gpt-5.4"}),
        )
    )

    resolved = await service.resolve_model("tenant-a", "openai/gpt-5.4")

    assert resolved.model != "openai/gpt-5.4"
    assert resolved.policy.is_model_enabled(resolved.model)
    assert resolved.was_remapped is True


@pytest.mark.asyncio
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
        TenantLLMService._validate_model_list(["google/gemini-2.5-flash"], "google")


def test_validate_model_list_rejects_whitespace_repair() -> None:
    with pytest.raises(ValueError, match="leading or trailing whitespace"):
        TenantLLMService._validate_model_list([" openai/gpt-5.4-mini "], "openai")


def test_validate_model_list_rejects_duplicates() -> None:
    with pytest.raises(ValueError, match="Duplicate BYO model id"):
        TenantLLMService._validate_model_list(["openai/gpt-5.4-mini", "openai/gpt-5.4-mini"], "openai")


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
        configured_providers=frozenset(),
        allowed_models=frozenset(),
        disabled_providers=frozenset({"openai"}),
        enabled_embedding_models=frozenset({SUPPORTED_EMBEDDING_MODEL_IDS[0]}),
    )

    assert policy.is_model_enabled(SUPPORTED_EMBEDDING_MODEL_IDS[0]) is True


@pytest.mark.asyncio
async def test_resolve_embedding_model_ignores_chat_provider_gates() -> None:
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset(),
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


@pytest.mark.asyncio
async def test_resolve_embedding_model_uses_the_selected_embedding_model() -> None:
    selected_model = "openai/text-embedding-3-large"
    policy = TenantModelPolicy(
        mode="platform",
        configured_providers=frozenset(),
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


@pytest.mark.asyncio
async def test_embedding_selection_marks_active_knowledge_bases_for_reindex() -> None:
    service = TenantLLMService()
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
    async def session_context():
        yield session

    db = SimpleNamespace(async_session_factory=session_context)

    @asynccontextmanager
    async def database_context(_tenant_id: str):
        yield db

    service._database_for_tenant = database_context  # type: ignore[method-assign]
    service._invalidate_tenant_caches = lambda _tenant_id: None  # type: ignore[method-assign]

    await service.set_embedding_model_availability(
        "tenant-a",
        enabled_embedding_models=["openai/text-embedding-3-large"],
        updated_by="user-a",
    )

    executed_sql = [str(call.args[0]) for call in session.execute.await_args_list]
    assert any("UPDATE knowledge_bases" in statement and "is_active IS TRUE" in statement for statement in executed_sql)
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


def test_openrouter_byo_model_options_include_catalog_discovered_models() -> None:
    try:
        discovered_id = _install_catalog_discovered_model(supports_tools=True)

        models = get_supported_byo_model_ids("openrouter")

        assert discovered_id in models
        assert discovered_id not in get_supported_model_ids()
    finally:
        clear_spec_overrides()


def test_byo_policy_reads_tool_incompatible_models_but_keeps_them_disabled() -> None:
    try:
        discovered_id = _install_catalog_discovered_model(supports_tools=False)

        policy = TenantLLMService()._build_model_policy_from_configs(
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
    finally:
        clear_spec_overrides()


@pytest.mark.asyncio
async def test_catalog_discovered_model_requires_byo_policy() -> None:
    try:
        discovered_id = _install_catalog_discovered_model(supports_tools=True)
        service = TenantLLMService()
        service.get_model_policy = AsyncMock(return_value=TenantModelPolicy("platform", frozenset(), frozenset()))

        with pytest.raises(TenantModelPolicyError, match="disabled"):
            await service.resolve_model("tenant-a", discovered_id, allow_fallback=False)

        service.get_model_policy = AsyncMock(return_value=_byo_policy(allowed={discovered_id}))
        resolved = await service.resolve_model("tenant-a", discovered_id, allow_fallback=False)

        assert resolved.model == discovered_id
    finally:
        clear_spec_overrides()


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


def test_build_model_policy_accepts_openrouter_provider() -> None:
    service = TenantLLMService()

    policy = service._build_model_policy_from_configs(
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
    monkeypatch.setenv("OR_SITE_URL", "https://syncly.example")
    monkeypatch.setenv("OR_APP_NAME", "Syncly Test")

    assert openrouter_litellm_params("sk-or-test") == {
        "api_key": "sk-or-test",
        "base_url": "https://openrouter.example/v1",
        "extra_headers": {
            "HTTP-Referer": "https://syncly.example",
            "X-OpenRouter-Title": "Syncly Test",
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

    assert "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0" in models
    assert "bedrock/amazon.titan-embed-text-v2:0" in models
    assert "bedrock/amazon.nova-pro-v1:0" not in models


def test_validate_byo_policy_ready_accepts_bedrock_chat_with_openai_embedding() -> None:
    service = TenantLLMService()

    policy = TenantModelPolicy(
        mode="byo",
        configured_providers=frozenset({"bedrock", "openai"}),
        allowed_models=frozenset(
            {
                "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
            }
        ),
    )

    service._validate_byo_policy_ready(policy)


def test_validate_model_list_accepts_supported_discovered_bedrock_model_ids_only_for_bedrock() -> None:
    service = TenantLLMService()
    unsupported_discovered_model = "bedrock/amazon.nova-pro-v1:0"
    static_model = "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"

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
                model_preferences={BEDROCK_DISCOVERED_MODEL_IDS_KEY: [discovered_model]},
            )
        ],
    )

    assert policy.configured_providers == frozenset({"bedrock"})
    assert policy.allowed_models == frozenset({discovered_model})


def test_build_model_policy_rejects_unsupported_bedrock_discovered_model_ids() -> None:
    service = TenantLLMService()
    discovered_model = "bedrock/amazon.nova-pro-v1:0"

    with pytest.raises(ValueError, match="Unsupported model"):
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
async def test_resolve_model_accepts_supported_bedrock_vision_model_for_vision_request() -> None:
    service = TenantLLMService()
    discovered_model = "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"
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


@pytest.mark.asyncio
async def test_get_model_policy_ignores_external_api_key_configs() -> None:
    service = TenantLLMService()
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
            dict.fromkeys(default_agentflow_helper_models()),
            None,
        )
    )

    policy = await service.get_model_policy("tenant-a")

    assert policy.configured_providers == frozenset()
    assert policy.allowed_models == frozenset()


@pytest.mark.asyncio
async def test_get_model_policy_ignores_dormant_byo_config_in_platform_mode() -> None:
    service = TenantLLMService()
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
            dict.fromkeys(default_agentflow_helper_models()),
            None,
        )
    )

    policy = await service.get_model_policy("tenant-a")

    assert policy.mode == "platform"
    assert policy.configured_providers == frozenset()
    assert policy.allowed_models == frozenset()


@pytest.mark.asyncio
async def test_get_model_policy_keeps_embedding_availability_separate_from_legacy_disabled_models() -> None:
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
            dict.fromkeys(default_agentflow_helper_models()),
            None,
        )
    )

    policy = await service.get_model_policy("tenant-a")

    assert policy.disabled_models == frozenset({embedding_model})
    assert policy.is_model_enabled(embedding_model) is True


@pytest.mark.asyncio
async def test_tenant_uses_custom_keys_reads_current_mode() -> None:
    service = TenantLLMService()
    service.get_llm_key_mode = AsyncMock(side_effect=["platform", "byo"])

    assert await service._tenant_uses_custom_keys("tenant-a") is False
    assert await service._tenant_uses_custom_keys("tenant-a") is True
    assert service.get_llm_key_mode.await_count == 2
