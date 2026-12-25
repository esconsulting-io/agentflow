from __future__ import annotations

from typing import Any

import pytest

from agentflow_core.plugins.contracts import ScopeRef
from agentflow_core.scoping.resource_binding_writes import ScopedResourceBinding
from agentflow_core.scoping.scoped_config_effective_service import (
    ScopedConfigEffectiveService,
    compute_effective_resource_bindings,
    compute_effective_resource_decisions,
    merge_json_objects,
)
from agentflow_core.scoping.scoped_config_override_service import ScopedConfigOverride


class _FakeOverrideService:
    def __init__(self, overrides: dict[tuple[str, str, str], ScopedConfigOverride]) -> None:
        self._overrides = overrides
        self.calls: list[tuple[str, tuple[ScopeRef, ...]]] = []

    async def list_overrides_for_path(self, *, provider: str, path: tuple[ScopeRef, ...]):
        self.calls.append((provider, path))
        return [
            self._overrides[(provider, scope.scope_type, scope.scope_id)]
            for scope in path
            if (provider, scope.scope_type, scope.scope_id) in self._overrides
        ]


class _FakeBindingService:
    def __init__(self, bindings: dict[tuple[str, str, str], list[ScopedResourceBinding]]) -> None:
        self._bindings = bindings
        self.calls: list[tuple[str, tuple[ScopeRef, ...]]] = []

    async def list_bindings_for_path(self, *, provider: str, path: tuple[ScopeRef, ...]):
        self.calls.append((provider, path))
        return [
            binding
            for scope in path
            for binding in self._bindings.get((provider, scope.scope_type, scope.scope_id), [])
        ]


def _override(
    *,
    scope_type: str,
    scope_id: str,
    document: dict[str, Any],
    display_name: str,
) -> ScopedConfigOverride:
    return ScopedConfigOverride(
        id=f"{scope_type}-{scope_id}",
        provider="external",
        scope_type=scope_type,
        scope_id=scope_id,
        display_name=display_name,
        override_document=document,
        created_by_user_id="user-1",
        updated_by_user_id="user-2",
        created_at=None,
        updated_at=None,
    )


def _binding(
    scope_type: str,
    scope_id: str,
    *,
    resource_type: str = "knowledge_base",
    resource_id: str = "kb-1",
    binding_action: str = "add",
    binding_document: dict[str, Any] | None = None,
) -> ScopedResourceBinding:
    return ScopedResourceBinding(
        id=f"binding-{scope_type}-{scope_id}-{resource_id}",
        provider="external",
        scope_type=scope_type,
        scope_id=scope_id,
        resource_type=resource_type,
        resource_id=resource_id,
        binding_action=binding_action,
        binding_document=binding_document or {},
        inheritance_policy="inherit",
        included_external_scope_ids=[],
        excluded_external_scope_ids=[],
        created_at=None,
        updated_at=None,
    )


def test_merge_json_objects_deep_merges_without_mutating_inputs() -> None:
    base = {
        "theme": {"mode": "light", "density": "comfortable"},
        "enabled": False,
        "items": [{"name": "base"}],
        "section": {"old": True},
    }
    override = {"theme": {"density": "compact"}, "enabled": True, "new": [{"name": "override"}], "section": None}
    merged = merge_json_objects(base, override)
    assert merged == {
        "theme": {"mode": "light", "density": "compact"},
        "enabled": True,
        "items": [{"name": "base"}],
        "new": [{"name": "override"}],
        "section": None,
    }
    merged["theme"]["mode"] = "dark"
    merged["items"][0]["name"] = "changed"
    merged["new"][0]["name"] = "changed"
    assert base == {
        "theme": {"mode": "light", "density": "comfortable"},
        "enabled": False,
        "items": [{"name": "base"}],
        "section": {"old": True},
    }
    assert override == {
        "theme": {"density": "compact"},
        "enabled": True,
        "new": [{"name": "override"}],
        "section": None,
    }


def test_hq_knowledge_base_deny_cannot_be_resurrected_by_child_add() -> None:
    bindings = [
        _binding("hq", "hq-1", resource_id="kb-shared", binding_action="remove"),
        _binding("account", "location-1", resource_id="kb-shared", binding_action="add"),
    ]
    leaf = ScopeRef(provider="external", scope_type="account", scope_id="location-1")

    assert compute_effective_resource_bindings(bindings, leaf_scope=leaf) == ()
    decisions = compute_effective_resource_decisions(bindings, leaf_scope=leaf)
    assert len(decisions) == 1
    assert decisions[0].resource_id == "kb-shared"
    assert decisions[0].enabled is False
    assert decisions[0].scope_type == "hq"


def test_non_kb_resource_policy_remains_last_write_wins() -> None:
    bindings = [
        _binding("hq", "hq-1", resource_type="tool", binding_action="remove"),
        _binding("account", "location-1", resource_type="tool", binding_action="add"),
    ]
    leaf = ScopeRef(provider="external", scope_type="account", scope_id="location-1")

    assert [binding.resource_id for binding in compute_effective_resource_bindings(bindings, leaf_scope=leaf)] == [
        "kb-1"
    ]
    assert compute_effective_resource_decisions(bindings, leaf_scope=leaf)[0].enabled is True


async def test_effective_config_applies_override_documents_in_path_order() -> None:
    override_service = _FakeOverrideService(
        {
            ("external", "product", "product-a"): _override(
                scope_type="product",
                scope_id="product-a",
                display_name="Fabrikam Fitness",
                document={"features": {"agent_lab": True}, "theme": {"density": "comfortable"}},
            ),
            ("external", "account", "hq"): _override(
                scope_type="account",
                scope_id="hq",
                display_name="Fabrikam Fitness HQ",
                document={"features": {"agent_lab": False}, "theme": {"accent": "blue"}},
            ),
        }
    )
    binding_service = _FakeBindingService({("external", "account", "hq"): [_binding("account", "hq")]})
    service = ScopedConfigEffectiveService(
        override_service=override_service,
        resource_binding_service=binding_service,
    )

    result = await service.get_effective_config(
        provider="external",
        path=[
            ScopeRef(provider="external", scope_type="product", scope_id="product-a"),
            ScopeRef(provider="external", scope_type="account", scope_id="hq"),
        ],
        tenant_baseline={"features": {"chat": True}, "theme": {"mode": "light"}},
    )

    assert result.provider == "external"
    assert [scope.scope_type for scope in result.path] == ["product", "account"]
    assert result.config == {
        "features": {"chat": True, "agent_lab": False},
        "theme": {"mode": "light", "density": "comfortable", "accent": "blue"},
    }
    assert [source.source_type for source in result.sources] == ["tenant_baseline", "override", "override"]
    assert [source.scope_id for source in result.sources[1:]] == ["product-a", "hq"]
    assert [binding.resource_id for binding in result.resource_bindings] == ["kb-1"]
    assert [binding.resource_id for binding in result.effective_resource_bindings] == ["kb-1"]
    assert [source.source_type for source in result.resource_binding_sources] == ["local"]
    assert override_service.calls == [("external", result.path)]
    assert binding_service.calls == [("external", result.path)]


@pytest.mark.parametrize(
    "path,message",
    [
        ([ScopeRef(provider="other", scope_type="account", scope_id="hq")], "path scope providers must match provider"),
        (
            [ScopeRef(provider="external", scope_type="account", scope_id="hq")] * 2,
            "path must not contain duplicate scope references",
        ),
    ],
)
async def test_effective_config_rejects_invalid_paths_before_storage_reads(path, message) -> None:
    overrides, bindings = _FakeOverrideService({}), _FakeBindingService({})
    service = ScopedConfigEffectiveService(override_service=overrides, resource_binding_service=bindings)
    with pytest.raises(ValueError, match=message):
        await service.get_effective_config(provider="external", path=path)
    assert overrides.calls == bindings.calls == []


async def test_effective_config_falls_back_to_inherited_override_when_leaf_is_deleted() -> None:
    override_service = _FakeOverrideService(
        {
            ("external", "team", "engineering"): _override(
                scope_type="team",
                scope_id="engineering",
                display_name="Engineering",
                document={"theme": {"density": "compact"}, "features": {"chat": True}},
            )
        }
    )
    service = ScopedConfigEffectiveService(
        override_service=override_service,
        resource_binding_service=_FakeBindingService({}),
    )

    result = await service.get_effective_config(
        provider="external",
        path=[
            ScopeRef(provider="external", scope_type="team", scope_id="engineering"),
            ScopeRef(provider="external", scope_type="user", scope_id="avery"),
        ],
        tenant_baseline={"theme": {"mode": "light"}, "features": {"chat": False, "wiki": True}},
    )

    assert result.config == {
        "theme": {"mode": "light", "density": "compact"},
        "features": {"chat": True, "wiki": True},
    }
    assert [source.scope_id for source in result.sources[1:]] == ["engineering"]
    assert override_service.calls == [("external", result.path)]


def test_effective_resource_bindings_apply_add_remove_and_override_in_path_order() -> None:
    leaf = ScopeRef(provider="external", scope_type="user", scope_id="avery")

    effective = compute_effective_resource_bindings(
        [
            _binding(
                "team",
                "engineering",
                resource_id="kb-1",
                binding_document={"limits": {"top_k": 8}, "label": "Team KB"},
            ),
            _binding("team", "engineering", resource_type="skill", resource_id="skill-1"),
            _binding("user", "avery", resource_id="kb-1", binding_action="remove"),
            _binding(
                "user",
                "avery",
                resource_type="skill",
                resource_id="skill-1",
                binding_action="override",
                binding_document={"limits": {"top_k": 3}},
            ),
            _binding("user", "avery", resource_id="kb-2", binding_document={"label": "Avery KB"}),
        ],
        leaf_scope=leaf,
    )

    assert [(binding.resource_type, binding.resource_id) for binding in effective] == [
        ("knowledge_base", "kb-2"),
        ("skill", "skill-1"),
    ]
    assert effective[0].source_type == "local"
    assert effective[0].binding_document == {"label": "Avery KB"}
    assert effective[1].source_type == "local"
    assert effective[1].binding_document == {"limits": {"top_k": 3}}


def test_override_after_removal_does_not_inherit_removed_document_or_implicitly_reenable():
    leaf = ScopeRef(provider="external", scope_type="account", scope_id="athens")
    bindings = [
        _binding(
            "product",
            "product-a",
            resource_type="branding",
            resource_id="default",
            binding_document={"theme": {"density": "comfortable"}},
        ),
        _binding(
            "hq",
            "hq-a",
            resource_type="branding",
            resource_id="default",
            binding_action="remove",
            binding_document={"assets": {"logo_url": "https://cdn.example/retired.svg"}},
        ),
        _binding(
            "account",
            "athens",
            resource_type="branding",
            resource_id="default",
            binding_action="override",
            binding_document={"theme": {"accent": "blue"}},
        ),
    ]
    [decision] = compute_effective_resource_decisions(bindings, leaf_scope=leaf)
    [binding] = compute_effective_resource_bindings(bindings, leaf_scope=leaf)
    assert decision.binding_document == binding.binding_document == {"theme": {"accent": "blue"}}
    assert decision.enabled is False
    assert decision.binding_action == "override"
    assert decision.binding_id == binding.binding_id == bindings[-1].id
    assert decision.source_type == binding.source_type == "local"


def test_effective_resource_decisions_preserve_remove_empty_and_provenance_for_all_strategies() -> None:
    leaf = ScopeRef(provider="external", scope_type="account", scope_id="athens")

    decisions = compute_effective_resource_decisions(
        [
            _binding("product", "mt", resource_type="tool", resource_id="slack", binding_action="add"),
            _binding("hq", "cousteau", resource_type="tool", resource_id="slack", binding_action="remove"),
            _binding("product", "mt", resource_type="knowledge_base", resource_id="kb-1"),
            _binding("hq", "cousteau", resource_type="knowledge_base", resource_id="kb-1", binding_action="remove"),
            _binding(
                "hq",
                "cousteau",
                resource_type="branding",
                resource_id="default",
                binding_action="override",
                binding_document={
                    "theme": {"accent": "blue"},
                    "assets": {
                        "logo_url": "https://cdn.example/hq-logo.svg",
                        "icon_url": "https://cdn.example/hq-icon.svg",
                    },
                },
            ),
            _binding(
                "account",
                "athens",
                resource_type="branding",
                resource_id="default",
                binding_action="override",
                binding_document={
                    "theme": {"density": "compact"},
                    "assets": {"logo_url": "https://cdn.example/account-logo.svg"},
                },
            ),
        ],
        leaf_scope=leaf,
    )

    by_key = {(decision.resource_type, decision.resource_id): decision for decision in decisions}
    assert by_key[("tool", "slack")].strategy == "enablement"
    assert by_key[("tool", "slack")].enabled is False
    assert by_key[("tool", "slack")].scope_type == "hq"
    assert by_key[("knowledge_base", "kb-1")].strategy == "catalog"
    assert by_key[("knowledge_base", "kb-1")].enabled is False
    assert by_key[("knowledge_base", "kb-1")].binding_action == "remove"
    assert by_key[("branding", "default")].strategy == "configuration"
    assert by_key[("branding", "default")].binding_document == {
        "theme": {"accent": "blue", "density": "compact"},
        "assets": {
            "logo_url": "https://cdn.example/account-logo.svg",
            "icon_url": "https://cdn.example/hq-icon.svg",
        },
    }
    assert by_key[("branding", "default")].source_type == "local"
