"""Resolve effective provider-scoped configuration from generic overrides."""

from __future__ import annotations

import copy
from dataclasses import dataclass
from typing import Any, Literal

from agentflow_core.plugins.contracts import ResourceDecisionStrategy, ScopeRef
from agentflow_core.plugins.registry import scoped_resource_remove_is_terminal, scoped_resource_strategy
from agentflow_core.scoping._scoped_storage_common import validate_json_object, validate_key, validate_scope_path
from agentflow_core.scoping.resource_binding_writes import ScopedResourceBinding
from agentflow_core.scoping.scoped_config_override_service import ScopedConfigOverride, ScopedConfigOverrideService
from agentflow_core.scoping.scoped_resource_binding_service import ScopedResourceBindingService
from agentflow_core.utils.json_merge import merge_json_objects
from agentflow_core.utils.json_types import JsonObject


@dataclass(frozen=True, slots=True)
class EffectiveConfigSource:
    source_type: Literal["tenant_baseline", "override"]
    provider: str | None
    scope_type: str | None
    scope_id: str | None
    display_name: str | None
    document: dict[str, Any]
    override_id: str | None = None


@dataclass(frozen=True, slots=True)
class EffectiveScopedConfig:
    provider: str
    path: tuple[ScopeRef, ...]
    config: dict[str, Any]
    sources: tuple[EffectiveConfigSource, ...]
    resource_bindings: tuple[ScopedResourceBinding, ...]
    effective_resource_bindings: tuple[EffectiveResourceBinding, ...]
    resource_binding_sources: tuple[EffectiveResourceBindingSource, ...]
    resource_decisions: tuple[EffectiveResourceDecision, ...] = ()


def _source_from_override(override: ScopedConfigOverride) -> EffectiveConfigSource:
    return EffectiveConfigSource(
        source_type="override",
        provider=override.provider,
        scope_type=override.scope_type,
        scope_id=override.scope_id,
        display_name=override.display_name,
        document=copy.deepcopy(override.override_document),
        override_id=override.id,
    )


@dataclass(frozen=True, slots=True)
class EffectiveResourceBindingSource:
    source_type: Literal["inherited", "local"]
    provider: str
    scope_type: str
    scope_id: str
    resource_type: str
    resource_id: str
    binding_action: str
    binding_document: dict[str, Any]
    binding_id: str | None


@dataclass(frozen=True, slots=True)
class EffectiveResourceBinding:
    resource_type: str
    resource_id: str
    binding_document: dict[str, Any]
    source_type: Literal["inherited", "local"]
    provider: str
    scope_type: str
    scope_id: str
    binding_id: str | None


@dataclass(frozen=True, slots=True)
class EffectiveResourceDecision:
    version: Literal["v1"]
    resource_type: str
    resource_id: str
    strategy: ResourceDecisionStrategy | None
    binding_action: str
    enabled: bool | None
    binding_document: dict[str, Any]
    source_type: Literal["inherited", "local"]
    provider: str
    scope_type: str
    scope_id: str
    binding_id: str | None

    @property
    def registered(self) -> bool:
        return self.strategy is not None


def _resource_source_from_binding(
    binding: ScopedResourceBinding,
    *,
    leaf_scope: ScopeRef | None,
) -> EffectiveResourceBindingSource:
    source_type: Literal["inherited", "local"] = "inherited"
    if (
        leaf_scope is not None
        and binding.scope_type == leaf_scope.scope_type
        and binding.scope_id == leaf_scope.scope_id
    ):
        source_type = "local"
    return EffectiveResourceBindingSource(
        source_type=source_type,
        provider=binding.provider,
        scope_type=binding.scope_type,
        scope_id=binding.scope_id,
        resource_type=binding.resource_type,
        resource_id=binding.resource_id,
        binding_action=binding.binding_action,
        binding_document=copy.deepcopy(binding.binding_document),
        binding_id=binding.id,
    )


def _bindings_from_decisions(decisions: tuple[EffectiveResourceDecision, ...]) -> tuple[EffectiveResourceBinding, ...]:
    """Compatibility catalog projection of the same authoritative decision history."""
    return tuple(
        EffectiveResourceBinding(
            resource_type=decision.resource_type,
            resource_id=decision.resource_id,
            binding_document=copy.deepcopy(decision.binding_document),
            source_type=decision.source_type,
            provider=decision.provider,
            scope_type=decision.scope_type,
            scope_id=decision.scope_id,
            binding_id=decision.binding_id,
        )
        for decision in decisions
        if decision.binding_action != "remove"
    )


def compute_effective_resource_bindings(
    bindings: list[ScopedResourceBinding] | tuple[ScopedResourceBinding, ...],
    *,
    leaf_scope: ScopeRef | None,
) -> tuple[EffectiveResourceBinding, ...]:
    return _bindings_from_decisions(compute_effective_resource_decisions(bindings, leaf_scope=leaf_scope))


def compute_effective_resource_decisions(
    bindings: list[ScopedResourceBinding] | tuple[ScopedResourceBinding, ...],
    *,
    leaf_scope: ScopeRef | None,
) -> tuple[EffectiveResourceDecision, ...]:
    """Reduce ordered binding history while preserving negative decisions and provenance."""

    decisions: dict[tuple[str, str], EffectiveResourceDecision] = {}
    terminal_removals: set[tuple[str, str]] = set()
    for binding in bindings:
        resource_type = binding.resource_type.strip().lower()
        key = (resource_type, binding.resource_id)
        if key in terminal_removals:
            continue
        previous = decisions.get(key)
        document = copy.deepcopy(binding.binding_document)
        if binding.binding_action == "override" and previous is not None and previous.binding_action != "remove":
            document = merge_json_objects(previous.binding_document, document)

        configured_enabled = document.get("enabled")
        enabled = configured_enabled if isinstance(configured_enabled, bool) else None
        if binding.binding_action == "remove":
            enabled = False
            if scoped_resource_remove_is_terminal(resource_type):
                terminal_removals.add(key)
        elif binding.binding_action == "add" and enabled is None:
            enabled = True
        elif binding.binding_action == "override" and enabled is None and previous is not None:
            enabled = previous.enabled

        source = _resource_source_from_binding(binding, leaf_scope=leaf_scope)
        decisions[key] = EffectiveResourceDecision(
            version="v1",
            resource_type=resource_type,
            resource_id=binding.resource_id,
            strategy=scoped_resource_strategy(resource_type),
            binding_action=binding.binding_action,
            enabled=enabled,
            binding_document=document,
            source_type=source.source_type,
            provider=binding.provider,
            scope_type=binding.scope_type,
            scope_id=binding.scope_id,
            binding_id=binding.id,
        )
    return tuple(decisions[key] for key in sorted(decisions))


class ScopedConfigEffectiveService:
    """Merge tenant baseline config with generic scoped override documents."""

    def __init__(
        self,
        *,
        override_service: ScopedConfigOverrideService | None = None,
        resource_binding_service: ScopedResourceBindingService | None = None,
    ) -> None:
        self._override_service = override_service or ScopedConfigOverrideService()
        self._resource_binding_service = resource_binding_service or ScopedResourceBindingService()

    async def get_effective_config(
        self,
        *,
        provider: str,
        path: list[ScopeRef] | tuple[ScopeRef, ...],
        tenant_baseline: JsonObject | None = None,
    ) -> EffectiveScopedConfig:
        normalized_provider = validate_key(provider, "provider")
        normalized_path = validate_scope_path(provider=normalized_provider, path=path)
        config = {} if tenant_baseline is None else validate_json_object(tenant_baseline, "tenant_baseline")
        sources: list[EffectiveConfigSource] = [
            EffectiveConfigSource(
                source_type="tenant_baseline",
                provider=normalized_provider,
                scope_type=None,
                scope_id=None,
                display_name="Tenant baseline",
                document=copy.deepcopy(config),
            )
        ]
        overrides = await self._override_service.list_overrides_for_path(
            provider=normalized_provider, path=normalized_path
        )
        for override in overrides:
            config = merge_json_objects(config, override.override_document)
            sources.append(_source_from_override(override))

        resource_bindings = await self._resource_binding_service.list_bindings_for_path(
            provider=normalized_provider, path=normalized_path
        )
        leaf_scope = normalized_path[-1] if normalized_path else None
        resource_binding_sources = tuple(
            _resource_source_from_binding(binding, leaf_scope=leaf_scope) for binding in resource_bindings
        )
        resource_decisions = compute_effective_resource_decisions(resource_bindings, leaf_scope=leaf_scope)
        effective_resource_bindings = _bindings_from_decisions(resource_decisions)

        return EffectiveScopedConfig(
            provider=normalized_provider,
            path=normalized_path,
            config=config,
            sources=tuple(sources),
            resource_bindings=tuple(resource_bindings),
            effective_resource_bindings=effective_resource_bindings,
            resource_binding_sources=resource_binding_sources,
            resource_decisions=resource_decisions,
        )
