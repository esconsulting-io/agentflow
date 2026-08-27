"""Resolve effective provider-scoped configuration from generic overrides."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
import copy
from dataclasses import dataclass
from typing import Any, Literal, cast

from framework.plugins.contracts import ResourceDecisionStrategy, ScopeRef
from framework.plugins.registry import scoped_resource_strategy_registry
from framework.services._scoped_storage_common import normalize_json_object, normalize_key, normalize_scope_path
from framework.services.scoped_config_override_service import ScopedConfigOverride, ScopedConfigOverrideService
from framework.services.scoped_resource_binding_service import ScopedResourceBinding, ScopedResourceBindingService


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


def merge_json_objects(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge JSON object config; later scoped overrides win."""

    merged = copy.deepcopy(base)
    for key, value in override.items():
        current = merged.get(key)
        if isinstance(current, dict) and isinstance(value, dict):
            merged[key] = merge_json_objects(current, value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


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


def compute_effective_resource_bindings(
    bindings: list[ScopedResourceBinding] | tuple[ScopedResourceBinding, ...],
    *,
    leaf_scope: ScopeRef | None,
) -> tuple[EffectiveResourceBinding, ...]:
    effective: dict[tuple[str, str], EffectiveResourceBinding] = {}
    denied_knowledge_bases: set[str] = set()
    for binding in bindings:
        key = (binding.resource_type, binding.resource_id)
        source = _resource_source_from_binding(binding, leaf_scope=leaf_scope)
        if binding.binding_action == "remove":
            effective.pop(key, None)
            if binding.resource_type == "knowledge_base":
                denied_knowledge_bases.add(binding.resource_id)
            continue
        if binding.resource_type == "knowledge_base" and binding.resource_id in denied_knowledge_bases:
            continue

        document = copy.deepcopy(binding.binding_document)
        if binding.binding_action == "override" and key in effective:
            document = merge_json_objects(effective[key].binding_document, document)

        effective[key] = EffectiveResourceBinding(
            resource_type=binding.resource_type,
            resource_id=binding.resource_id,
            binding_document=document,
            source_type=source.source_type,
            provider=binding.provider,
            scope_type=binding.scope_type,
            scope_id=binding.scope_id,
            binding_id=binding.id,
        )

    return tuple(effective[key] for key in sorted(effective))


def compute_effective_resource_decisions(
    bindings: list[ScopedResourceBinding] | tuple[ScopedResourceBinding, ...],
    *,
    leaf_scope: ScopeRef | None,
) -> tuple[EffectiveResourceDecision, ...]:
    """Reduce ordered binding history while preserving negative decisions and provenance."""

    decisions: dict[tuple[str, str], EffectiveResourceDecision] = {}
    denied_knowledge_bases: set[str] = set()
    for binding in bindings:
        resource_type = binding.resource_type.strip().lower()
        key = (resource_type, binding.resource_id)
        if resource_type == "knowledge_base" and binding.resource_id in denied_knowledge_bases:
            continue
        previous = decisions.get(key)
        document = copy.deepcopy(binding.binding_document)
        if binding.binding_action == "override" and previous is not None:
            document = merge_json_objects(previous.binding_document, document)

        configured_enabled = document.get("enabled")
        enabled = configured_enabled if isinstance(configured_enabled, bool) else None
        if binding.binding_action == "remove":
            enabled = False
            if resource_type == "knowledge_base":
                denied_knowledge_bases.add(binding.resource_id)
        elif binding.binding_action == "add" and enabled is None:
            enabled = True
        elif binding.binding_action == "override" and enabled is None and previous is not None:
            enabled = previous.enabled

        source = _resource_source_from_binding(binding, leaf_scope=leaf_scope)
        registered_strategy = scoped_resource_strategy_registry.get(resource_type)
        decisions[key] = EffectiveResourceDecision(
            version="v1",
            resource_type=resource_type,
            resource_id=binding.resource_id,
            strategy=registered_strategy.strategy if registered_strategy is not None else None,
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
        tenant_baseline: dict[str, Any] | None = None,
    ) -> EffectiveScopedConfig:
        normalized_provider = normalize_key(provider, "provider")
        normalized_path = normalize_scope_path(provider=normalized_provider, path=path)
        config = normalize_json_object(tenant_baseline or {}, "tenant_baseline")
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
        overrides = await self._list_overrides_for_path(provider=normalized_provider, path=normalized_path)
        for override in overrides:
            config = merge_json_objects(config, override.override_document)
            sources.append(_source_from_override(override))

        resource_bindings = await self._list_bindings_for_path(provider=normalized_provider, path=normalized_path)
        leaf_scope = normalized_path[-1] if normalized_path else None
        resource_binding_sources = tuple(
            _resource_source_from_binding(binding, leaf_scope=leaf_scope) for binding in resource_bindings
        )
        effective_resource_bindings = compute_effective_resource_bindings(resource_bindings, leaf_scope=leaf_scope)
        resource_decisions = compute_effective_resource_decisions(resource_bindings, leaf_scope=leaf_scope)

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

    async def _list_overrides_for_path(
        self,
        *,
        provider: str,
        path: tuple[ScopeRef, ...],
    ) -> list[ScopedConfigOverride]:
        list_for_path = getattr(self._override_service, "list_overrides_for_path", None)
        if callable(list_for_path):
            typed_list_for_path = cast(Callable[..., Awaitable[list[ScopedConfigOverride]]], list_for_path)
            return await typed_list_for_path(provider=provider, path=path)

        overrides: list[ScopedConfigOverride] = []
        for scope in path:
            override = await self._override_service.get_override(
                provider=scope.provider,
                scope_type=scope.scope_type,
                scope_id=scope.scope_id,
            )
            if override is not None:
                overrides.append(override)
        return overrides

    async def _list_bindings_for_path(
        self,
        *,
        provider: str,
        path: tuple[ScopeRef, ...],
    ) -> list[ScopedResourceBinding]:
        list_for_path = getattr(self._resource_binding_service, "list_bindings_for_path", None)
        if callable(list_for_path):
            typed_list_for_path = cast(Callable[..., Awaitable[list[ScopedResourceBinding]]], list_for_path)
            return await typed_list_for_path(provider=provider, path=path)

        bindings: list[ScopedResourceBinding] = []
        for scope in path:
            bindings.extend(
                await self._resource_binding_service.list_bindings(
                    provider=scope.provider,
                    scope_type=scope.scope_type,
                    scope_id=scope.scope_id,
                )
            )
        return bindings
