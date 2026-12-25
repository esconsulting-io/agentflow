"""Immutable model lookup tables published by configured extension policies."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from agentflow_core.llm.model_pricing import ExtensionModelPricingProvenance
    from agentflow_core.llm.model_registry import ModelSpec


@dataclass(frozen=True, slots=True)
class ExtensionPlatformModelPolicyContribution:
    """Code-owned model specs and platform-only replacements from one extension."""

    policy_id: str
    model_specs: Mapping[str, ModelSpec]
    platform_model_replacements: Mapping[str, str]
    production_model_pricing: Mapping[str, ExtensionModelPricingProvenance] = field(
        default_factory=lambda: MappingProxyType({})
    )


class PlatformModelView:
    """Keep read-only catalog lookups independent of extension registration."""

    def __init__(self) -> None:
        self.refresh([])

    def refresh(self, model_policies: list[ExtensionPlatformModelPolicyContribution]) -> None:
        self._model_specs = MappingProxyType(
            {model_id: spec for policy in model_policies for model_id, spec in policy.model_specs.items()}
        )
        self._model_pricing = MappingProxyType(
            {
                model_id: provenance
                for policy in model_policies
                for model_id, provenance in policy.production_model_pricing.items()
            }
        )
        self._model_replacements = MappingProxyType(
            {
                source_id: target_id
                for policy in model_policies
                for source_id, target_id in policy.platform_model_replacements.items()
            }
        )

    def platform_model_specs(self) -> dict[str, ModelSpec]:
        return dict(self._model_specs)

    def platform_model_spec(self, model_id: str) -> ModelSpec | None:
        return self._model_specs.get(model_id)

    def production_model_pricing_for_model(self, model_id: str) -> ExtensionModelPricingProvenance | None:
        return self._model_pricing.get(model_id)

    def platform_model_replacements(self) -> dict[str, str]:
        return dict(self._model_replacements)


platform_models = PlatformModelView()
