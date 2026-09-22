"""Shared, default-deny authority selection for extension-owned model prices."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from config import settings as config_settings
from framework.billing.model_spec_pricing import model_spec_rate_card_entries
from framework.billing.provider_rate_cards import ProviderRateCard
from framework.extensions.contributions import (
    ExtensionModelPricingProvenance,
    ExtensionModelPricingSource,
)
from framework.extensions.model_pricing import (
    ExtensionModelPricingContributionError,
    build_extension_model_pricing_provenance,
)
from framework.llm.model_registry import get_code_model_spec, get_extension_model_pricing_provenance, get_model_provider


class ExtensionModelPricingNotEffectiveError(ValueError):
    """An explicitly authorized schedule is not yet effective for this request."""


class ExtensionModelPricingProvenanceMismatchError(ValueError):
    """The live extension schedule no longer matches its registered digest."""


@dataclass(frozen=True, slots=True)
class ExtensionModelPricingAuthority:
    provenance: ExtensionModelPricingProvenance
    authority: Literal["extension_model_spec", "provider_rate_card"]


def build_extension_model_spec_rate_card(
    *,
    model_id: str,
    operation: str,
    provenance: ExtensionModelPricingProvenance,
) -> ProviderRateCard | None:
    """Build the content-addressed synthetic card for one extension schedule."""
    if operation != "chat_completion":
        return None
    try:
        # Production authorization names the extension's checked-in schedule.
        # Runtime catalog overlays are discovery/UI inputs and must never be
        # able to replace the authorized billing evidence.
        spec = get_code_model_spec(model_id)
    except KeyError:
        return None
    try:
        current_provenance = build_extension_model_pricing_provenance(
            policy_id=provenance.policy_id,
            model_id=model_id,
            spec=spec,
            source=ExtensionModelPricingSource(
                source_artifact=provenance.source_artifact,
                effective_at=provenance.effective_at,
                source_version=provenance.source_version,
            ),
        )
    except ExtensionModelPricingContributionError as exc:
        raise ExtensionModelPricingProvenanceMismatchError(model_id) from exc
    if current_provenance != provenance:
        raise ExtensionModelPricingProvenanceMismatchError(model_id)
    provider = get_model_provider(model_id, default=None)
    if provider is None:
        return None
    return ProviderRateCard(
        rate_card_id=f"extension-model-spec:{provenance.content_digest}",
        billing_scope_id=None,
        provider=provider,
        source=f"extension_model_spec:{provenance.policy_id}:{provenance.source_artifact}",
        source_version=provenance.source_version,
        currency="USD",
        effective_from=provenance.effective_at,
        entries=model_spec_rate_card_entries(model=model_id, spec=spec),
    )


def select_extension_model_pricing_authority(
    *,
    model_id: str,
    operation: str,
    effective_at: datetime,
) -> ExtensionModelPricingAuthority | None:
    """Choose the installation authority for one explicitly opted-in exact model."""
    provenance = get_extension_model_pricing_provenance(model_id)
    if provenance is None or get_model_provider(model_id, default=None) != "bedrock" or operation != "chat_completion":
        return None
    if effective_at.tzinfo is None or effective_at.utcoffset() is None:
        raise ValueError("extension pricing authority effective_at must be timezone-aware")
    mode = config_settings.AGENTFLOW_BEDROCK_EXTENSION_PRICING_MODE
    if mode == "extension_primary" and provenance.effective_at > effective_at:
        raise ExtensionModelPricingNotEffectiveError(model_id)
    return ExtensionModelPricingAuthority(
        provenance=provenance,
        authority="extension_model_spec" if mode == "extension_primary" else "provider_rate_card",
    )


__all__ = [
    "ExtensionModelPricingAuthority",
    "ExtensionModelPricingNotEffectiveError",
    "ExtensionModelPricingProvenanceMismatchError",
    "build_extension_model_spec_rate_card",
    "select_extension_model_pricing_authority",
]
