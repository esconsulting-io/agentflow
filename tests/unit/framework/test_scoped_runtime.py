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

_UNSET = object()


def _principal(
    *,
    scope_path: list[dict] | None = None,
    effective_config: dict | None = None,
    resource_bindings: list[dict] | None = None,
    effective_resource_bindings: list[dict] | None | object = _UNSET,
    governed_resource_types: list[str] | None | object = _UNSET,
):
    raw_bindings = list(resource_bindings or [])
    effective_config_detail = {
        "provider": "external",
        "resourceBindings": raw_bindings,
    }
    if effective_resource_bindings is _UNSET:
        effective_resource_bindings = raw_bindings if raw_bindings else None
    if governed_resource_types is _UNSET:
        governed_resource_types = (
            sorted(
                {
                    binding.get("resource_type") or binding.get("resourceType")
                    for binding in raw_bindings
                    if binding.get("resource_type") or binding.get("resourceType")
                }
            )
            if raw_bindings
            else None
        )
    effective_config_detail["effectiveResourceBindings"] = effective_resource_bindings
    effective_config_detail["governedResourceTypes"] = governed_resource_types
    return SimpleNamespace(
        runtime_provider="external",
        runtime_scope_path=list(scope_path or []),
        runtime_effective_config=dict(effective_config or {}),
        runtime_context={"effectiveConfigDetail": effective_config_detail},
    )


def test_runtime_scoped_config_is_noop_without_scope_path() -> None:
    principal = _principal(
        effective_config={
            "settings": {"general": {"showReasoning": False}},
            "resources": {"knowledge_bases": ["kb-scope"]},
        },
        resource_bindings=[
            {"resource_type": "knowledge_base", "resource_id": "kb-bound"},
        ],
    )
    request = SimpleNamespace(knowledge_bases=None, skills=None, artifacts=None)
    user_settings = {"general": {"showReasoning": True}}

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
                "appearance": {"chatBackgroundCss": "scoped"},
                "general": {"showReasoning": False},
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
        "appearance": {"chatBackgroundCss": "base"},
        "general": {"followUpEnabled": True},
    }

    merged = merge_runtime_effective_settings(user_settings, principal)
    resources = apply_runtime_effective_resources_to_request(request, principal)

    assert merged == {
        "appearance": {"chatBackgroundCss": "scoped"},
        "general": {"followUpEnabled": True, "showReasoning": False},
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
        {"model": {"selectedChatAgentId": " padded "}},
        {"general": {"showReasoning": "yes"}},
        {"general": {"titleRegenerationInterval": 0}},
    ],
)
def test_runtime_effective_config_rejects_invalid_settings(settings: dict) -> None:
    with pytest.raises(ValueError):
        validate_runtime_effective_config({"settings": settings})


def test_runtime_effective_config_rejects_legacy_top_level_settings() -> None:
    with pytest.raises(ValueError, match="must be nested under settings: model"):
        validate_runtime_effective_config({"model": {"selectedChatAgentId": None}})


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


def test_runtime_scoped_resources_preserve_empty_policy_by_type_and_leave_other_types_unaffected() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
        effective_config={
            "resources": {
                "knowledge_bases": ["kb-from-config"],
                "skills": ["skill-from-config"],
                "artifacts": ["artifact-from-config"],
            }
        },
        resource_bindings=[
            {"resource_type": "knowledge_base", "resource_id": "kb-inherited", "binding_action": "add"},
            {"resource_type": "knowledge_base", "resource_id": "kb-inherited", "binding_action": "remove"},
            {"resource_type": "skill", "resource_id": "skill-bound", "binding_action": "override"},
        ],
        effective_resource_bindings=[
            {
                "resource_type": "skill",
                "resource_id": "skill-bound",
                "source_type": "local",
            }
        ],
        governed_resource_types=["knowledge_base", "skill"],
    )

    resources = runtime_effective_resources(principal)

    assert resources.knowledge_bases == []
    assert resources.skills == ["skill-bound"]
    assert resources.artifacts == ["artifact-from-config"]


def test_runtime_scoped_resources_fall_back_only_when_no_binding_policy_exists() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
        effective_config={"resources": {"knowledge_bases": ["kb-from-config"]}},
        effective_resource_bindings=None,
        governed_resource_types=None,
    )

    assert runtime_effective_resources(principal).knowledge_bases == ["kb-from-config"]


def test_runtime_scoped_resources_safely_reduce_legacy_short_lived_token_bindings() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
        effective_config={"resources": {"knowledge_bases": ["kb-from-config"]}},
        resource_bindings=[
            {"resource_type": "knowledge_base", "resource_id": "kb-inherited", "binding_action": "add"},
            {"resource_type": "knowledge_base", "resource_id": "kb-inherited", "binding_action": "remove"},
        ],
    )
    detail = principal.runtime_context["effectiveConfigDetail"]
    detail.pop("effectiveResourceBindings")
    detail.pop("governedResourceTypes")

    assert runtime_effective_resources(principal).knowledge_bases == []


def test_runtime_scoped_config_is_noop_for_default_provider() -> None:
    principal = _principal(
        scope_path=[{"provider": "default", "scopeType": "tenant", "scopeId": "tenant-a"}],
        effective_config={"settings": {"general": {"showReasoning": False}}},
        resource_bindings=[{"resource_type": "knowledge_base", "resource_id": "kb-bound"}],
    )
    principal.runtime_provider = "default"
    principal.runtime_context["provider"] = "default"
    request = SimpleNamespace(knowledge_bases=None, skills=None, artifacts=None)
    user_settings = {"general": {"showReasoning": True}}

    assert merge_runtime_effective_settings(user_settings, principal) is user_settings
    assert runtime_effective_resources(principal).knowledge_bases is None
    apply_runtime_effective_resources_to_request(request, principal)
    assert request.knowledge_bases is None
