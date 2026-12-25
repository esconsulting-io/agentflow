from dataclasses import asdict
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agentflow_core.content_sources.registry import extension_registry
from agentflow_core.database.connection import tenant_context
from agentflow_core.execution import scoped_runtime
from agentflow_core.execution.scoped_runtime import (
    RuntimeModelPolicyOverlay,
    apply_runtime_effective_resources_to_request,
    apply_runtime_model_policy_overlay,
    constrain_runtime_memory_policy,
    executable_is_enabled_by_runtime_decisions,
    merge_runtime_effective_model_policy,
    merge_runtime_effective_settings,
    runtime_denied_managed_file_document_ids,
    runtime_denied_managed_file_names,
    runtime_effective_resources,
    runtime_managed_file_is_enabled,
    runtime_model_policy_overlay,
    runtime_resource_decisions,
    runtime_resource_is_enabled,
    validate_runtime_effective_config,
)
from agentflow_core.integrations.dependency_metadata import ToolIntegrationDependency
from agentflow_core.llm.tenant_model_policy import TenantModelPolicy
from agentflow_core.memory_policy import MemoryPolicy
from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.scoping.resource_binding_writes import ScopedResourceBinding
from agentflow_core.scoping.scoped_config_effective_service import compute_effective_resource_decisions
from agentflow_core.tenant_models.model_settings import SUPPORTED_PROVIDER_IDS
from agentflow_core.tools.registry import GlobalToolRegistry
from agentflow_core.tools.tool import Tool
from tests.utils.principal_fakes import principal_namespace

_UNSET = object()


def _principal(
    *,
    scope_path: list[dict] | None = None,
    effective_config: dict | None = None,
    resource_bindings: list[dict] | None = None,
    effective_resource_bindings: list[dict] | None | object = _UNSET,
    governed_resource_types: list[str] | None | object = _UNSET,
    resource_decisions: list[dict] | None = None,
):
    raw_bindings = list(resource_bindings or [])
    effective_config_detail = {
        "provider": "external",
        "resourceBindings": raw_bindings,
        "resourceDecisions": list(resource_decisions or []),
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
    return principal_namespace(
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


def test_legacy_managed_file_aliases_are_available_for_pre_ranking_filters() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
        resource_decisions=[
            {
                "version": "v1",
                "registered": True,
                "strategy": "catalog",
                "resource_type": "managed_file",
                "resource_id": "legacy-file.md",
                "binding_action": "remove",
                "enabled": False,
                "scope_type": "hq_account",
                "scope_id": "hq-1",
            },
            {
                "version": "v1",
                "registered": True,
                "strategy": "catalog",
                "resource_type": "managed_file",
                "resource_id": "kb-1/doc-canonical",
                "binding_action": "remove",
                "enabled": False,
                "scope_type": "hq_account",
                "scope_id": "hq-1",
            },
        ],
    )

    assert runtime_denied_managed_file_document_ids(principal, kb_id="kb-1") == [
        "legacy-file.md",
        "doc-canonical",
    ]
    assert runtime_denied_managed_file_names(principal) == ["legacy-file.md"]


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
    request = SimpleNamespace(knowledge_bases=None, skills=None, artifacts=["artifact-from-config"])
    user_settings = {
        "appearance": {"chatBackgroundCss": "base"},
        "general": {"followUpEnabled": True},
        "capabilities": {"memoryEnabled": True, "memoryLearningEnabled": True, "chatSearchEnabled": True},
    }

    merged = merge_runtime_effective_settings(user_settings, principal)
    resources = apply_runtime_effective_resources_to_request(request, principal)

    assert merged == {
        "appearance": {"chatBackgroundCss": "scoped"},
        "general": {"followUpEnabled": True, "showReasoning": False},
        "capabilities": {"memoryEnabled": True, "memoryLearningEnabled": False, "chatSearchEnabled": False},
    }
    assert resources.knowledge_bases == ["kb-bound"]
    assert resources.skills == ["skill-from-config"]
    assert resources.artifacts == ["artifact-from-config"]
    assert request.knowledge_bases == ["kb-bound"]
    assert request.skills == ["skill-from-config"]
    assert request.artifacts == ["artifact-from-config"]


def test_runtime_scoped_catalog_rejects_explicit_widening_and_preserves_explicit_empty() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "hq", "scopeId": "hq-1"}],
        resource_decisions=[
            {
                "version": "v1",
                "resource_type": "knowledge_base",
                "resource_id": "kb-allowed",
                "strategy": "catalog",
                "binding_action": "add",
                "enabled": True,
                "scope_type": "hq",
                "scope_id": "hq-1",
                "registered": True,
            },
            {
                "version": "v1",
                "resource_type": "knowledge_base",
                "resource_id": "kb-denied",
                "strategy": "catalog",
                "binding_action": "remove",
                "enabled": False,
                "scope_type": "hq",
                "scope_id": "hq-1",
                "registered": True,
            },
        ],
    )

    empty_request = SimpleNamespace(knowledge_bases=[], skills=None, artifacts=None)
    apply_runtime_effective_resources_to_request(empty_request, principal)
    assert empty_request.knowledge_bases == []

    widened_request = SimpleNamespace(
        knowledge_bases=["kb-allowed", "kb-denied"],
        skills=None,
        artifacts=None,
    )
    with pytest.raises(ValueError, match="kb-denied"):
        apply_runtime_effective_resources_to_request(widened_request, principal)


def test_runtime_sparse_catalog_remove_does_not_replace_omitted_baseline_with_empty_maximum() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "hq", "scopeId": "hq-1"}],
        resource_decisions=[
            {
                "version": "v1",
                "resource_type": "skill",
                "resource_id": "skill-denied",
                "strategy": "catalog",
                "binding_action": "remove",
                "enabled": False,
                "scope_type": "hq",
                "scope_id": "hq-1",
                "registered": True,
            }
        ],
    )
    request = SimpleNamespace(knowledge_bases=None, skills=None, artifacts=None)

    resources = apply_runtime_effective_resources_to_request(request, principal)

    assert resources.skills is None
    assert request.skills is None


@pytest.mark.parametrize("field, resource_type", [("skills", "skill"), ("artifacts", "artifact_type")])
@pytest.mark.parametrize("action, enabled", [("add", True), ("override", False), ("remove", False)])
@pytest.mark.parametrize("requested", [None, [], ["tenant-default-resource"]])
def test_hq_catalog_binding_preserves_tenant_defaults_and_explicit_selection(
    field, resource_type, action, enabled, requested
) -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "hq_account", "scopeId": "hq-1"}],
        effective_resource_bindings=(
            [{"resource_type": resource_type, "resource_id": "hq-resource"}] if action != "remove" else []
        ),
        governed_resource_types=[resource_type],
        resource_decisions=[
            {
                "version": "v1",
                "resource_type": resource_type,
                "resource_id": "hq-resource",
                "strategy": "catalog",
                "binding_action": action,
                "enabled": enabled,
                "scope_type": "hq_account",
                "scope_id": "hq-1",
                "registered": True,
            }
        ],
    )
    request = SimpleNamespace(knowledge_bases=None, skills=None, artifacts=None)
    setattr(request, field, requested)

    apply_runtime_effective_resources_to_request(request, principal)

    assert getattr(request, field) == requested
    assert runtime_resource_is_enabled(
        principal, resource_type=resource_type, resource_name="tenant-default", resource_id="tenant-default-resource"
    )
    assert (
        runtime_resource_is_enabled(
            principal, resource_type=resource_type, resource_name="hq-custom", resource_id="hq-resource"
        )
        is enabled
    )
    if not enabled:
        denied = SimpleNamespace(knowledge_bases=None, skills=None, artifacts=None)
        setattr(denied, field, ["hq-resource"])
        with pytest.raises(ValueError, match="hq-resource"):
            apply_runtime_effective_resources_to_request(denied, principal)


@pytest.mark.parametrize("field, resource_type", [("skills", "skill"), ("artifacts", "artifact_type")])
@pytest.mark.parametrize("configured", [[], ["tenant-default-resource"]])
def test_hq_catalog_addition_cannot_widen_explicit_configured_maximum(field, resource_type, configured) -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "hq_account", "scopeId": "hq-1"}],
        effective_config={"resources": {field: configured}},
        effective_resource_bindings=[{"resource_type": resource_type, "resource_id": "hq-resource"}],
        governed_resource_types=[resource_type],
    )
    request = SimpleNamespace(knowledge_bases=None, skills=None, artifacts=None)

    apply_runtime_effective_resources_to_request(request, principal)

    assert getattr(request, field) == configured
    denied = SimpleNamespace(knowledge_bases=None, skills=None, artifacts=None)
    setattr(denied, field, ["hq-resource"])
    with pytest.raises(ValueError, match="hq-resource"):
        apply_runtime_effective_resources_to_request(denied, principal)


def test_runtime_memory_policy_can_narrow_but_never_widen_request_policy() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "hq", "scopeId": "hq-1"}],
        effective_config={
            "memoryPolicy": {
                "archival_auto_recall": False,
                "conversation_auto_recall": True,
                "min_score": 0.5,
                "archival_limit": 5,
                "conversation_limit": 3,
                "conversation_max_chars": 2000,
                "include_user_core": False,
                "include_agent_core": True,
            }
        },
    )
    request_policy = MemoryPolicy(
        archival_auto_recall=True,
        conversation_auto_recall=False,
        min_score=0.25,
        archival_limit=10,
        conversation_limit=1,
        conversation_max_chars=3000,
        include_user_core=True,
        include_agent_core=False,
    )

    constrained = constrain_runtime_memory_policy(request_policy, principal)

    assert constrained == MemoryPolicy(
        archival_auto_recall=False,
        conversation_auto_recall=False,
        min_score=0.5,
        archival_limit=5,
        conversation_limit=1,
        conversation_max_chars=2000,
        include_user_core=False,
        include_agent_core=False,
    )


def test_partial_memory_configuration_preserves_unspecified_inherited_policy_fields() -> None:
    partial_binding = ScopedResourceBinding(
        id="memory-athens",
        provider="external",
        scope_type="account",
        scope_id="athens",
        resource_type="memory_policy",
        resource_id="default",
        binding_action="override",
        binding_document={"archival_limit": 3},
        inheritance_policy="inherit",
        included_external_scope_ids=[],
        excluded_external_scope_ids=[],
        created_at=None,
        updated_at=None,
    )
    decision = compute_effective_resource_decisions(
        [partial_binding],
        leaf_scope=ScopeRef(provider="external", scope_type="account", scope_id="athens"),
    )[0]
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "athens"}],
        resource_decisions=[asdict(decision) | {"registered": decision.registered}],
    )
    inherited_policy = MemoryPolicy(
        archival_auto_recall=True,
        conversation_auto_recall=True,
        min_score=0.45,
        archival_limit=7,
        conversation_limit=4,
        conversation_max_chars=2400,
        include_user_core=True,
        include_agent_core=True,
    )

    assert constrain_runtime_memory_policy(inherited_policy, principal) == MemoryPolicy(
        archival_auto_recall=True,
        conversation_auto_recall=True,
        min_score=0.45,
        archival_limit=3,
        conversation_limit=4,
        conversation_max_chars=2400,
        include_user_core=True,
        include_agent_core=True,
    )


def test_configuration_decisions_project_effective_documents_into_runtime_consumers() -> None:
    bindings = [
        ScopedResourceBinding(
            id="brand-athens",
            provider="external",
            scope_type="account",
            scope_id="athens",
            resource_type="branding",
            resource_id="default",
            binding_action="override",
            binding_document={
                "company_name": "Athens Cycle",
                "overview": "Athens account",
                "assets": {"logo_url": "https://cdn.example/athens.svg"},
            },
            inheritance_policy="inherit",
            included_external_scope_ids=[],
            excluded_external_scope_ids=[],
            created_at=None,
            updated_at=None,
        ),
        ScopedResourceBinding(
            id="memory-athens",
            provider="external",
            scope_type="account",
            scope_id="athens",
            resource_type="memory_policy",
            resource_id="default",
            binding_action="override",
            binding_document={
                "archival_auto_recall": False,
                "conversation_auto_recall": True,
                "min_score": 0.6,
                "archival_limit": 4,
                "conversation_limit": 2,
                "conversation_max_chars": 1800,
                "include_user_core": False,
                "include_agent_core": True,
            },
            inheritance_policy="inherit",
            included_external_scope_ids=[],
            excluded_external_scope_ids=[],
            created_at=None,
            updated_at=None,
        ),
    ]
    decisions = compute_effective_resource_decisions(
        bindings,
        leaf_scope=ScopeRef(provider="external", scope_type="account", scope_id="athens"),
    )
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "athens"}],
        resource_decisions=[asdict(decision) | {"registered": decision.registered} for decision in decisions],
    )

    from agentflow_core.first_party.brand.overview import apply_runtime_brand_profile
    from agentflow_core.settings.tenant_config_store import apply_runtime_brand_assets

    assert apply_runtime_brand_profile({"company_name": "Tenant", "overview": "Tenant overview"}, principal) == {
        "company_name": "Athens Cycle",
        "overview": "Athens account",
    }
    assert constrain_runtime_memory_policy(MemoryPolicy(), principal) == MemoryPolicy(
        archival_auto_recall=False,
        conversation_auto_recall=False,
        min_score=0.6,
        archival_limit=4,
        conversation_limit=1,
        conversation_max_chars=1800,
        include_user_core=False,
        include_agent_core=True,
    )
    assert apply_runtime_brand_assets({"logo_url": "https://cdn.example/tenant.svg"}, principal) == {
        "logo_url": "https://cdn.example/athens.svg"
    }
    assert runtime_resource_decisions(principal)[("branding", "default")].binding_document == {
        "company_name": "Athens Cycle",
        "overview": "Athens account",
        "assets": {"logo_url": "https://cdn.example/athens.svg"},
    }


def test_removed_configuration_decision_resets_to_canonical_tenant_config() -> None:
    removed = compute_effective_resource_decisions(
        [
            ScopedResourceBinding(
                id="brand-reset",
                provider="external",
                scope_type="account",
                scope_id="athens",
                resource_type="branding",
                resource_id="default",
                binding_action="remove",
                binding_document={},
                inheritance_policy="inherit",
                included_external_scope_ids=[],
                excluded_external_scope_ids=[],
                created_at=None,
                updated_at=None,
            ),
            ScopedResourceBinding(
                id="memory-reset",
                provider="external",
                scope_type="account",
                scope_id="athens",
                resource_type="memory_policy",
                resource_id="default",
                binding_action="remove",
                binding_document={},
                inheritance_policy="inherit",
                included_external_scope_ids=[],
                excluded_external_scope_ids=[],
                created_at=None,
                updated_at=None,
            ),
        ],
        leaf_scope=ScopeRef(provider="external", scope_type="account", scope_id="athens"),
    )
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "athens"}],
        effective_config={
            "branding": {"company_name": "Scoped legacy"},
            "memoryPolicy": {"archival_auto_recall": False},
        },
        resource_decisions=[asdict(decision) | {"registered": decision.registered} for decision in removed],
    )

    from agentflow_core.first_party.brand.overview import apply_runtime_brand_profile

    assert apply_runtime_brand_profile({"company_name": "Database tenant"}, principal) == {
        "company_name": "Database tenant"
    }
    baseline_policy = MemoryPolicy(archival_auto_recall=True)
    assert constrain_runtime_memory_policy(baseline_policy, principal) is baseline_policy


def test_empty_branding_configuration_resets_assets_without_legacy_config_fallback() -> None:
    empty_branding = compute_effective_resource_decisions(
        [
            ScopedResourceBinding(
                id="brand-empty",
                provider="external",
                scope_type="account",
                scope_id="athens",
                resource_type="branding",
                resource_id="default",
                binding_action="override",
                binding_document={},
                inheritance_policy="inherit",
                included_external_scope_ids=[],
                excluded_external_scope_ids=[],
                created_at=None,
                updated_at=None,
            )
        ],
        leaf_scope=ScopeRef(provider="external", scope_type="account", scope_id="athens"),
    )[0]
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "athens"}],
        effective_config={"brandAssets": {"logo_url": "https://cdn.example/legacy-scoped.svg"}},
        resource_decisions=[asdict(empty_branding) | {"registered": empty_branding.registered}],
    )

    from agentflow_core.settings.tenant_config_store import apply_runtime_brand_assets

    assert apply_runtime_brand_assets({"logo_url": "https://cdn.example/tenant.svg"}, principal) == {
        "logo_url": "https://cdn.example/tenant.svg"
    }


def test_runtime_resource_decisions_preserve_negative_catalog_policy_and_reject_unknown_strategy() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "hq", "scopeId": "hq-1"}],
        resource_decisions=[
            {
                "version": "v1",
                "resource_type": "knowledge_base",
                "resource_id": "kb-1",
                "strategy": "catalog",
                "binding_action": "remove",
                "enabled": False,
                "scope_type": "hq",
                "scope_id": "hq-1",
                "registered": True,
            }
        ],
    )

    decisions = runtime_resource_decisions(principal)
    assert decisions[("knowledge_base", "kb-1")].enabled is False
    assert decisions[("knowledge_base", "kb-1")].scope_id == "hq-1"

    unknown = _principal(
        scope_path=[{"provider": "external", "scopeType": "hq", "scopeId": "hq-1"}],
        resource_decisions=[
            {
                "version": "v1",
                "resource_type": "future_resource",
                "resource_id": "future-1",
                "strategy": None,
                "binding_action": "add",
                "enabled": True,
                "scope_type": "hq",
                "scope_id": "hq-1",
                "registered": False,
            }
        ],
    )
    with pytest.raises(ValueError, match="unregistered scoped runtime resource strategy"):
        runtime_resource_decisions(unknown)


def test_runtime_resource_decisions_are_maximum_authority_for_explicit_ids() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "hq", "scopeId": "hq-1"}],
        resource_decisions=[
            {
                "version": "v1",
                "resource_type": "tool",
                "resource_id": "slack-tool-id",
                "strategy": "enablement",
                "binding_action": "remove",
                "enabled": False,
                "scope_type": "hq",
                "scope_id": "hq-1",
                "registered": True,
            }
        ],
    )

    assert not runtime_resource_is_enabled(
        principal,
        resource_type="tool",
        resource_name="add_slack_reaction",
        resource_id="slack-tool-id",
    )
    assert runtime_resource_is_enabled(
        principal,
        resource_type="tool",
        resource_name="unaffected_baseline_tool",
    )


def test_governed_knowledge_base_catalog_is_exact_even_without_decisions() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
        effective_resource_bindings=[{"resource_type": "knowledge_base", "resource_id": "kb-legacy"}],
        governed_resource_types=["knowledge_base"],
    )

    assert runtime_resource_is_enabled(
        principal,
        resource_type="knowledge_base",
        resource_name="Legacy",
        resource_id="kb-legacy",
    )
    assert not runtime_resource_is_enabled(
        principal,
        resource_type="knowledge_base",
        resource_name="Sibling local",
        resource_id="kb-sibling",
    )


def test_runtime_managed_file_decision_accepts_kb_qualified_resource_id() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
        resource_decisions=[
            {
                "version": "v1",
                "resource_type": "managed_file",
                "resource_id": "kb-1/doc-1",
                "strategy": "partitioned",
                "binding_action": "remove",
                "enabled": False,
                "scope_type": "account",
                "scope_id": "account-1",
                "registered": True,
            }
        ],
    )

    assert not runtime_managed_file_is_enabled(
        principal,
        kb_id="kb-1",
        document_id="doc-1",
        resource_name="report.md",
    )
    assert runtime_managed_file_is_enabled(
        principal,
        kb_id="kb-1",
        document_id="doc-2",
        resource_name="untouched.md",
    )


def test_runtime_catalog_decisions_overlay_without_hiding_untouched_defaults() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "hq", "scopeId": "hq-1"}],
        effective_config={"resources": {"knowledge_bases": ["kb-disabled", "kb-untouched"]}},
        resource_decisions=[
            {
                "version": "v1",
                "resource_type": "knowledge_base",
                "resource_id": "kb-disabled",
                "strategy": "catalog",
                "binding_action": "remove",
                "enabled": False,
                "scope_type": "hq",
                "scope_id": "hq-1",
                "registered": True,
            }
        ],
    )

    assert runtime_effective_resources(principal).knowledge_bases == ["kb-untouched"]


def test_runtime_sparse_catalog_decision_preserves_omitted_server_baseline() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "hq", "scopeId": "hq-1"}],
        resource_decisions=[
            {
                "version": "v1",
                "resource_type": "knowledge_base",
                "resource_id": "kb-unbound",
                "strategy": "catalog",
                "binding_action": "add",
                "enabled": True,
                "scope_type": "hq",
                "scope_id": "hq-1",
                "registered": True,
            }
        ],
    )

    assert runtime_effective_resources(principal).knowledge_bases is None


def test_runtime_sparse_catalog_decision_constrains_explicit_request_without_hiding_untouched_defaults() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "hq", "scopeId": "hq-1"}],
        resource_decisions=[
            {
                "version": "v1",
                "resource_type": "knowledge_base",
                "resource_id": "kb-disabled",
                "strategy": "catalog",
                "binding_action": "remove",
                "enabled": False,
                "scope_type": "hq",
                "scope_id": "hq-1",
                "registered": True,
            }
        ],
    )
    untouched = SimpleNamespace(knowledge_bases=["kb-untouched"], skills=None, artifacts=None)
    denied = SimpleNamespace(
        knowledge_bases=["kb-untouched", "kb-disabled"],
        skills=None,
        artifacts=None,
    )

    apply_runtime_effective_resources_to_request(untouched, principal)
    assert untouched.knowledge_bases == ["kb-untouched"]
    with pytest.raises(ValueError, match="kb-disabled"):
        apply_runtime_effective_resources_to_request(denied, principal)


def test_runtime_integration_decision_uses_production_provider_id() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "hq", "scopeId": "hq-1"}],
        resource_decisions=[
            {
                "version": "v1",
                "resource_type": "integration",
                "resource_id": "reddit",
                "strategy": "enablement",
                "binding_action": "remove",
                "enabled": False,
                "scope_type": "hq",
                "scope_id": "hq-1",
                "registered": True,
            }
        ],
    )
    executable = SimpleNamespace(
        id="tool-1",
        name="reddit_tool",
        role="tool",
        mcp_config=None,
        integration_dependencies=(ToolIntegrationDependency(provider_id="reddit"),),
    )

    assert not executable_is_enabled_by_runtime_decisions(
        runtime_resource_decisions(principal),
        executable=executable,
        resource_name=executable.name,
    )


def test_artifact_type_decisions_constrain_artifact_catalog() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
        effective_config={"resources": {"artifacts": ["report", "chart"]}},
        resource_decisions=[
            {
                "version": "v1",
                "resource_type": "artifact_type",
                "resource_id": "chart",
                "strategy": "catalog",
                "binding_action": "remove",
                "enabled": False,
                "scope_type": "account",
                "scope_id": "account-1",
                "registered": True,
            }
        ],
    )

    assert runtime_effective_resources(principal).artifacts == ["report"]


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


def test_runtime_effective_config_migrates_legacy_root_show_reasoning_override() -> None:
    effective_config = {
        "features": {"runtimeScoped": True},
        "general": {"show_reasoning": False},
        "settings": {"general": {"followUpEnabled": False}},
    }

    assert validate_runtime_effective_config(effective_config) == {
        "features": {"runtimeScoped": True},
        "settings": {
            "general": {
                "followUpEnabled": False,
                "showReasoning": False,
            },
        },
    }


@pytest.mark.parametrize(
    "effective_config",
    [
        {"general": {"showReasoning": False}},
        {"general": {"show_reasoning": "false"}},
        {"general": {"show_reasoning": False, "streaming_enabled": True}},
    ],
)
def test_runtime_effective_config_rejects_unrecognized_root_general_shapes(effective_config: dict) -> None:
    with pytest.raises(ValueError, match="must be nested under settings: general"):
        validate_runtime_effective_config(effective_config)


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
        SUPPORTED_PROVIDER_IDS,
        frozenset(),
        enabled_models=frozenset({"openai/gpt-5.4-mini", "xai/grok-4.3"}),
        disabled_providers=frozenset({"google"}),
        disabled_models=frozenset({"anthropic/claude-haiku-4-5-20251001"}),
    )

    merged = merge_runtime_effective_model_policy(policy, principal)

    assert merged.mode == "platform"
    assert merged.allowed_models == frozenset()
    assert merged.enabled_models == frozenset({"openai/gpt-5.4-mini"})
    assert merged.disabled_providers == frozenset({"google", "xai"})
    assert merged.disabled_models == frozenset({"anthropic/claude-haiku-4-5-20251001", "openai/gpt-5.4"})


def test_runtime_model_policy_overlay_can_be_snapshotted_without_the_principal() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "product", "scopeId": "product-1"}],
        effective_config={
            "modelAccess": {
                "allowedModels": [
                    "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
                    "bedrock/not-allowed-by-tenant",
                ],
                "disabledProviders": ["openai"],
            },
        },
    )
    base_policy = TenantModelPolicy(
        "byo",
        frozenset({"bedrock"}),
        frozenset(
            {
                "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
                "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
            }
        ),
        enabled_models=frozenset(
            {
                "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
                "bedrock/anthropic.claude-sonnet-4-20250514-v1:0",
            }
        ),
        disabled_models=frozenset({"bedrock/anthropic.claude-sonnet-4-20250514-v1:0"}),
    )

    overlay = runtime_model_policy_overlay(principal)

    assert overlay == RuntimeModelPolicyOverlay(
        allowed_models=frozenset(
            {
                "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
                "bedrock/not-allowed-by-tenant",
            }
        ),
        disabled_providers=frozenset({"openai"}),
    )
    assert apply_runtime_model_policy_overlay(base_policy, overlay) == TenantModelPolicy(
        "byo",
        frozenset({"bedrock"}),
        frozenset({"bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"}),
        enabled_models=frozenset({"bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"}),
        disabled_models=frozenset({"bedrock/anthropic.claude-sonnet-4-20250514-v1:0"}),
        disabled_providers=frozenset({"openai"}),
        runtime_allowed_models=frozenset(
            {
                "bedrock/anthropic.claude-3-5-haiku-20241022-v1:0",
                "bedrock/not-allowed-by-tenant",
            }
        ),
    )


def test_runtime_model_policy_snapshot_rejects_malformed_restriction_values() -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "product", "scopeId": "product-1"}],
        effective_config={"modelAccess": {"disabledProviders": ["openai", 7]}},
    )

    with pytest.raises(ValueError, match=r"disabledProviders\[1\] must be a non-empty unpadded string"):
        runtime_model_policy_overlay(principal)


def test_runtime_allowed_models_intersect_across_overlay_and_tenant_policy() -> None:
    base_policy = TenantModelPolicy(
        "platform",
        SUPPORTED_PROVIDER_IDS,
        frozenset(),
        enabled_models=frozenset({"openai/gpt-5.4-mini", "openai/gpt-5.4"}),
        disabled_providers=frozenset({"google"}),
        disabled_models=frozenset({"openai/gpt-5.4"}),
    )
    overlay = RuntimeModelPolicyOverlay(
        allowed_models=frozenset({"openai/gpt-5.4-mini", "xai/grok-4.3"}),
        disabled_providers=frozenset({"openai"}),
    )

    merged = apply_runtime_model_policy_overlay(base_policy, overlay)

    assert merged.is_model_enabled("openai/gpt-5.4-mini") is False
    assert merged.is_model_enabled("openai/gpt-5.4") is False
    assert merged.is_model_enabled("xai/grok-4.3") is False
    assert merged.disabled_providers == frozenset({"google", "openai"})

    byo_policy = TenantModelPolicy(
        "byo",
        frozenset({"bedrock"}),
        frozenset({"bedrock/anthropic.claude-sonnet-4-20250514-v1:0"}),
    )
    byo_overlay = RuntimeModelPolicyOverlay(
        allowed_models=frozenset({"bedrock/anthropic.claude-3-5-haiku-20241022-v1:0"}),
    )
    merged_byo = apply_runtime_model_policy_overlay(byo_policy, byo_overlay)

    assert merged_byo.allowed_models == frozenset()
    assert merged_byo.is_model_enabled("bedrock/anthropic.claude-3-5-haiku-20241022-v1:0") is False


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
    assert resources.skills == ["skill-from-config"]
    assert resources.artifacts == ["artifact-from-config"]


def test_empty_governed_kb_projection_denies_direct_resource_access() -> None:
    """A signed empty KB projection is deny-all, including direct ID paths."""
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
        effective_resource_bindings=[],
        governed_resource_types=["knowledge_base"],
    )

    assert runtime_effective_resources(principal).knowledge_bases == []
    assert not runtime_resource_is_enabled(
        principal,
        resource_type="knowledge_base",
        resource_name="Tenant policy",
        resource_id="kb-tenant-policy",
    )


def test_governed_kb_projection_uses_canonical_id_over_colliding_name() -> None:
    """A denied KB name cannot impersonate another KB's allowed catalog id."""
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
        effective_resource_bindings=[
            {"resource_type": "knowledge_base", "resource_id": "kb-allowed", "binding_action": "add"}
        ],
        governed_resource_types=["knowledge_base"],
    )

    assert runtime_resource_is_enabled(
        principal,
        resource_type="knowledge_base",
        resource_name="Allowed KB",
        resource_id="kb-allowed",
    )
    assert not runtime_resource_is_enabled(
        principal,
        resource_type="knowledge_base",
        resource_name="kb-allowed",
        resource_id="kb-denied",
    )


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


@pytest.mark.parametrize(
    "binding",
    [
        None,
        {"resource_type": "knowledge_base", "binding_action": "remove"},
        {"resource_type": "knowledge_base", "resource_id": "kb-inherited", "binding_action": "unknown"},
    ],
)
def test_malformed_legacy_binding_cannot_leave_inherited_resource_enabled(binding) -> None:
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
        effective_config={"resources": {"knowledge_bases": ["kb-from-config"]}},
        resource_bindings=[
            {"resource_type": "knowledge_base", "resource_id": "kb-inherited", "binding_action": "add"},
        ],
    )
    detail = principal.runtime_context["effectiveConfigDetail"]
    detail["resourceBindings"] = [
        {"resource_type": "knowledge_base", "resource_id": "kb-inherited", "binding_action": "add"},
        binding,
    ]
    detail.pop("effectiveResourceBindings")
    detail.pop("governedResourceTypes")
    with pytest.raises(ValueError, match="Runtime resource binding"):
        runtime_effective_resources(principal)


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


def test_scoped_tool_decision_matches_a_code_defined_tool_bound_to_its_catalog_id() -> None:
    """A code-defined tool must answer to the catalog id its bindings reference.

    Tools declared in code mint a process-local UUID at construction, so the
    same tool carries a different id in every process and on every
    instantiation. Scoped resource bindings reference the catalog row, so an
    unbound tool can never be matched by one: the override resolves correctly,
    travels in the signed session, and then silently fails to apply - failing
    open on a decision an operator made deliberately.
    """

    catalog_id = "e1f58960-f1b0-4a7f-99fc-ecca0024a556"
    tool = Tool(func=lambda: None, name="calculator", description="Does arithmetic.")
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "account", "scopeId": "account-1"}],
        resource_decisions=[
            {
                "version": "v1",
                "resource_type": "tool",
                "resource_id": catalog_id,
                "strategy": "enablement",
                "binding_action": "remove",
                "enabled": False,
                "scope_type": "account",
                "scope_id": "account-1",
                "registered": True,
            }
        ],
    )

    # The generated id is unrelated to the catalog row, so nothing can match it.
    assert tool.id != catalog_id
    assert runtime_resource_is_enabled(
        principal,
        resource_type="tool",
        resource_name=tool.name,
        resource_id=tool.id,
    )

    tool.bind_catalog_id(catalog_id)

    assert tool.id == catalog_id
    assert not runtime_resource_is_enabled(
        principal,
        resource_type="tool",
        resource_name=tool.name,
        resource_id=tool.id,
    )


def _tool_rule(resource_id: str) -> dict[str, object]:
    return {
        "version": "v1",
        "resource_type": "tool",
        "resource_id": resource_id,
        "strategy": "enablement",
        "binding_action": "remove",
        "enabled": False,
        "scope_type": "account",
        "scope_id": "account-1",
        "registered": True,
    }


async def test_a_tool_is_refused_loudly_unless_its_id_is_known_in_the_callers_tenant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a tool that a rule by ID cannot be compared with runs, or is refused without an error event.

    An ID an older package binds to the registered definition, which all tenants share, does not identify the tool.
    """
    errors: list[tuple[str, dict[str, object]]] = []
    monkeypatch.setattr(scoped_runtime.logger, "error", lambda _message, *, event, data: errors.append((event, data)))
    definition = Tool(func=lambda: None, name="calculator", description="Does arithmetic.")
    GlobalToolRegistry().register_tool(definition)
    scope_path = [{"provider": "external", "scopeType": "account", "scopeId": "account-1"}]
    removed_id, other_id = str(uuid4()), str(uuid4())
    by_id = runtime_resource_decisions(
        _principal(scope_path=scope_path, resource_decisions=[_tool_rule(removed_id), _tool_rule("another_tool")])
    )
    by_name = runtime_resource_decisions(
        _principal(scope_path=scope_path, resource_decisions=[_tool_rule("another_tool")])
    )

    def enabled(decisions, tool: Tool) -> bool:
        return executable_is_enabled_by_runtime_decisions(decisions, executable=tool, resource_name=tool.name)

    removed, other = definition.with_catalog_id(removed_id), definition.with_catalog_id(other_id)
    definition.bind_catalog_id(other_id)
    async with tenant_context("tenant-a"):
        assert enabled(by_name, definition)
        assert not enabled(by_id, removed)
        assert enabled(by_id, other)
        assert errors == []
        assert not enabled(by_id, definition)
    assert errors == [
        (
            "scoped_runtime.tool_identity_unresolved",
            {"tenant": "tenant-a", "tool_name": "calculator", "rule_count": 1},
        )
    ]
    assert (removed.id, other.id, definition.id) == (removed_id, other_id, other_id)


def test_binding_a_catalog_id_rejects_an_empty_identity() -> None:
    """Adopting a blank id would leave the tool unmatchable while looking bound."""

    tool = Tool(func=lambda: None, name="calculator", description="Does arithmetic.")
    with pytest.raises(ValueError):
        tool.bind_catalog_id("")


@pytest.mark.parametrize("tenant_mode", [True, False])
def test_chat_settings_scope_respects_extension_mode(monkeypatch: pytest.MonkeyPatch, tenant_mode: bool) -> None:
    monkeypatch.setattr(extension_registry, "uses_tenant_chat_settings", lambda: tenant_mode)
    baseline = {
        "general": {"verbose_enabled": False, "title_regeneration_interval": 10},
        "capabilities": {"memoryEnabled": True, "memoryLearningEnabled": True, "chatSearchEnabled": True},
    }
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "hq", "scopeId": "hq-1"}],
        effective_config={"settings": {"general": {"verbose_enabled": True, "title_regeneration_interval": 3}}},
    )
    result = merge_runtime_effective_settings(baseline, principal)
    assert result == {
        "general": {
            "verbose_enabled": not tenant_mode,
            "title_regeneration_interval": 10 if tenant_mode else 3,
        },
        "capabilities": {"memoryEnabled": True, "memoryLearningEnabled": tenant_mode, "chatSearchEnabled": tenant_mode},
    }
    assert baseline == {
        "general": {"verbose_enabled": False, "title_regeneration_interval": 10},
        "capabilities": {"memoryEnabled": True, "memoryLearningEnabled": True, "chatSearchEnabled": True},
    }


@pytest.mark.parametrize("field", ["memoryEnabled", "memoryLearningEnabled", "chatSearchEnabled"])
def test_signed_memory_grants_cannot_override_user_opt_out(field: str) -> None:
    base = {"capabilities": {"memoryEnabled": True, "memoryLearningEnabled": True, "chatSearchEnabled": True}}
    base["capabilities"][field] = False
    principal = _principal(
        scope_path=[{"provider": "external", "scopeType": "product", "scopeId": "p"}],
        effective_config={
            "settings": {
                "capabilities": {"memoryEnabled": True, "memoryLearningEnabled": True, "chatSearchEnabled": True}
            }
        },
    )
    assert merge_runtime_effective_settings(base, principal)["capabilities"][field] is False
