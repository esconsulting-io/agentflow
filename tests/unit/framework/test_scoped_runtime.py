from types import SimpleNamespace

import pytest

from framework.execution.scoped_runtime import (
    RuntimeModelPolicyOverlay,
    apply_runtime_effective_resources_to_request,
    apply_runtime_model_policy_overlay,
    merge_runtime_effective_model_policy,
    merge_runtime_effective_settings,
    runtime_effective_resources,
    runtime_model_policy_overlay,
    validate_runtime_effective_config,
)
from framework.services.tenant_llm_service import TenantModelPolicy


def _principal(
    *,
    scope_path: list[dict] | None = None,
    effective_config: dict | None = None,
    resource_bindings: list[dict] | None = None,
):
    effective_config_detail = {
        "provider": "external",
        "resourceBindings": list(resource_bindings or []),
    }
    return SimpleNamespace(
        runtime_provider="external",
        runtime_scope_path=list(scope_path or []),
        runtime_effective_config=dict(effective_config or {}),
        runtime_context={"effectiveConfigDetail": effective_config_detail},
    )


def test_runtime_scoped_config_is_noop_without_scope_path() -> None:
    principal = _principal(
        effective_config={
            "settings": {"model": {"selectedModel": "openai/gpt-5.4-mini"}},
            "resources": {"knowledge_bases": ["kb-scope"]},
        },
        resource_bindings=[
            {"resource_type": "knowledge_base", "resource_id": "kb-bound"},
        ],
    )
    request = SimpleNamespace(knowledge_bases=None, skills=None, artifacts=None)
    user_settings = {"model": {"selectedModel": "openai/gpt-5.4"}}

    merged = merge_runtime_effective_settings(user_settings, principal)
    resources = apply_runtime_effective_resources_to_request(request, principal)

    assert merged is user_settings
    assert resources.knowledge_bases is None
    assert request.knowledge_bases is None
    assert request.skills is None
    assert request.artifacts is None


def test_runtime_scoped_config_applies_settings_and_resource_bindings() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "product", "scopeId": "product-1"}],
        effective_config={
            "settings": {
                "model": {"selectedModel": "openai/gpt-5.4-mini"},
                "general": {"reasoningEffort": "low"},
            },
            "resources": {
                "knowledge_bases": ["kb-from-config"],
                "skills": ["skill-from-config"],
                "artifacts": ["artifact-from-config"],
            },
        },
        resource_bindings=[
            {"resource_type": "knowledge_base", "resource_id": "kb-bound"},
            {"resourceType": "skill", "resourceId": "skill-bound"},
            {"resource_type": "artifact", "resource_id": "artifact-bound"},
            {"resource_type": "knowledge_base", "resource_id": "kb-bound"},
        ],
    )
    request = SimpleNamespace(knowledge_bases=None, skills=None, artifacts=["explicit-artifact"])
    user_settings = {
        "model": {"selectedModel": "openai/gpt-5.4", "subAgentModel": "openai/gpt-5.4"},
        "general": {"reasoningSummary": "auto"},
    }

    merged = merge_runtime_effective_settings(user_settings, principal)
    resources = apply_runtime_effective_resources_to_request(request, principal)

    assert merged == {
        "model": {"selectedModel": "openai/gpt-5.4-mini", "subAgentModel": "openai/gpt-5.4"},
        "general": {"reasoningSummary": "auto", "reasoningEffort": "low"},
    }
    assert resources.knowledge_bases == ["kb-bound"]
    assert resources.skills == ["skill-bound"]
    assert resources.artifacts == ["artifact-bound"]
    assert request.knowledge_bases == ["kb-bound"]
    assert request.skills == ["skill-bound"]
    assert request.artifacts == ["explicit-artifact"]


@pytest.mark.parametrize(
    "settings",
    [
        {"model": {"selectedModel": "unsupported/model"}},
        {"general": {"reasoningEffort": "extreme"}},
        {"general": {"reasoningSummary": "verbose"}},
    ],
)
def test_runtime_effective_config_rejects_invalid_settings(settings: dict) -> None:
    with pytest.raises(ValueError):
        validate_runtime_effective_config({"settings": settings})


def test_runtime_effective_config_rejects_legacy_top_level_settings() -> None:
    with pytest.raises(ValueError, match="must be nested under settings: model"):
        validate_runtime_effective_config({"model": {"selectedModel": "openai/gpt-5.4-mini"}})


def test_runtime_scoped_config_applies_model_policy_availability() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "product", "scopeId": "product-1"}],
        effective_config={
            "modelAccess": {
                "allowedModels": ["openai/gpt-5.4-mini"],
                "disabledProviders": ["xai"],
                "disabledModels": ["openai/gpt-5.4"],
            },
        },
    )
    policy = TenantModelPolicy(
        "platform",
        frozenset(),
        frozenset(),
        disabled_providers=frozenset({"google"}),
        disabled_models=frozenset({"anthropic/claude-haiku-4-5-20251001"}),
    )

    merged = merge_runtime_effective_model_policy(policy, principal)

    assert merged.mode == "platform"
    assert merged.allowed_models == frozenset({"openai/gpt-5.4-mini"})
    assert merged.disabled_providers == frozenset({"xai"})
    assert merged.disabled_models == frozenset({"openai/gpt-5.4"})


def test_runtime_model_policy_overlay_can_be_snapshotted_without_the_principal() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "product", "scopeId": "product-1"}],
        effective_config={
            "modelAccess": {
                "allowedModels": ["bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"],
                "disabledProviders": ["openai"],
            },
        },
    )
    base_policy = TenantModelPolicy(
        "byo",
        frozenset({"bedrock"}),
        frozenset({"bedrock/anthropic.claude-sonnet-4-20250514-v1:0"}),
    )

    overlay = runtime_model_policy_overlay(principal)

    assert overlay == RuntimeModelPolicyOverlay(
        allowed_models=frozenset({"bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"}),
        disabled_providers=frozenset({"openai"}),
    )
    assert apply_runtime_model_policy_overlay(base_policy, overlay) == TenantModelPolicy(
        "byo",
        frozenset({"bedrock"}),
        frozenset({"bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"}),
        disabled_providers=frozenset({"openai"}),
    )


def test_runtime_scoped_resources_fall_back_to_effective_config_resources() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "product", "scopeId": "product-1"}],
        effective_config={"resources": {"knowledge_bases": [], "skills": ["brand"]}},
    )

    resources = runtime_effective_resources(principal)

    assert resources.knowledge_bases == []
    assert resources.skills == ["brand"]
    assert resources.artifacts is None


def test_runtime_scoped_config_is_noop_for_default_provider() -> None:
    principal = _principal(
        scope_path=[{"provider": "default", "scopeType": "tenant", "scopeId": "tenant-a"}],
        effective_config={"settings": {"model": {"selectedModel": "openai/gpt-5.4-mini"}}},
        resource_bindings=[{"resource_type": "knowledge_base", "resource_id": "kb-bound"}],
    )
    principal.runtime_provider = "default"
    principal.runtime_context["provider"] = "default"
    request = SimpleNamespace(knowledge_bases=None, skills=None, artifacts=None)
    user_settings = {"model": {"selectedModel": "openai/gpt-5.4"}}

    assert merge_runtime_effective_settings(user_settings, principal) is user_settings
    assert runtime_effective_resources(principal).knowledge_bases is None
    apply_runtime_effective_resources_to_request(request, principal)
    assert request.knowledge_bases is None
