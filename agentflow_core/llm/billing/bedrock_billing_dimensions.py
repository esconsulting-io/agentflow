"""Exact request dimensions that select Amazon Bedrock token prices."""

from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Literal

from agentflow_core.utils.validation import is_exact_str

BedrockRoutingType = Literal["in_region", "geo", "global"]

_AWS_REGION_RE = re.compile(r"^(?:[a-z]{2}(?:-gov)?-[a-z0-9-]+-\d+)$")
_GEO_PROFILE_PREFIXES = frozenset({"apac", "au", "eu", "jp", "us"})
_BEDROCK_PREFIXES = ("bedrock/converse/", "bedrock/")


class BedrockBillingDimensionError(ValueError):
    """A Bedrock request does not identify one exact AWS pricing route."""


@dataclass(frozen=True, slots=True)
class BedrockBillingDimensions:
    source_region: str
    routing_type: BedrockRoutingType

    def as_request_dimensions(self) -> dict[str, str]:
        return {
            "source_region": self.source_region,
            "routing_type": self.routing_type,
        }


def _provider_model_id(model: str) -> str:
    if type(model) is not str or not model or model != model.strip():
        raise BedrockBillingDimensionError("Bedrock model must be a non-empty, unpadded string")
    for prefix in _BEDROCK_PREFIXES:
        if model.startswith(prefix):
            provider_model = model.removeprefix(prefix)
            if provider_model:
                return provider_model
    raise BedrockBillingDimensionError("Bedrock billing dimensions require a provider-qualified Bedrock model")


def bedrock_routing_type(model: str) -> BedrockRoutingType:
    """Classify only AWS model IDs whose routing semantics are explicit."""
    provider_model = _provider_model_id(model)
    if provider_model.startswith("arn:"):
        raise BedrockBillingDimensionError(
            "Bedrock inference-profile ARNs require explicit routing metadata; an ARN alone is not price-safe"
        )
    first_component, separator, remainder = provider_model.partition(".")
    if not separator or not remainder:
        raise BedrockBillingDimensionError("Bedrock model ID does not expose an exact routing type")
    if first_component == "global":
        return "global"
    if first_component in _GEO_PROFILE_PREFIXES:
        return "geo"
    return "in_region"


def bedrock_pricing_model_id(model: str) -> str:
    """Map an explicit AWS routing profile ID to its foundation-model rate key."""
    provider_model = _provider_model_id(model)
    if provider_model.startswith("arn:"):
        raise BedrockBillingDimensionError(
            "Bedrock inference-profile ARNs require explicit model and routing metadata for exact pricing"
        )
    first_component, separator, remainder = provider_model.partition(".")
    if separator and first_component in _GEO_PROFILE_PREFIXES | {"global"}:
        provider_model = remainder
    return f"bedrock/{provider_model}"


def bedrock_billing_dimensions(*, model: str, source_region: str) -> BedrockBillingDimensions:
    """Return pre-dispatch AWS price selectors without SDK-default inference."""
    if type(source_region) is not str or not is_exact_str(source_region):
        raise BedrockBillingDimensionError("Bedrock source_region must be explicit and unpadded")
    if _AWS_REGION_RE.fullmatch(source_region) is None:
        raise BedrockBillingDimensionError(f"Bedrock source_region {source_region!r} is not a valid AWS region ID")
    return BedrockBillingDimensions(
        source_region=source_region,
        routing_type=bedrock_routing_type(model),
    )
