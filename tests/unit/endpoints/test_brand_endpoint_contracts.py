"""Exact-contract tests for Brand settings endpoint payload models."""

from __future__ import annotations

from pydantic import ValidationError
import pytest

from agentflow_core.app.endpoints.brand_profile import BrandProfileBase
from agentflow_core.app.endpoints.tenant_settings import TenantBrandAssets


@pytest.mark.parametrize("field,value", [("tagline", "We make things"), ("autofill_available", True)])
def test_brand_profile_rejects_unknown_top_level_fields(field, value) -> None:
    with pytest.raises(ValidationError):
        BrandProfileBase.model_validate({field: value})


def test_brand_profile_rejects_unknown_nested_fields() -> None:
    with pytest.raises(ValidationError):
        BrandProfileBase.model_validate(
            {
                "colors": [
                    {
                        "role": "key",
                        "name": "Brand Green",
                        "hex": "#81FBA5",
                        "unsupported": "surprise",
                    }
                ]
            }
        )


@pytest.mark.parametrize("rule", ["", "   "])
def test_brand_profile_rejects_blank_color_usage_rules(rule: str) -> None:
    with pytest.raises(ValidationError):
        BrandProfileBase.model_validate({"color_usage_rules": [rule]})


@pytest.mark.parametrize("weight", ["", "   "])
def test_brand_profile_rejects_blank_typography_weights(weight: str) -> None:
    with pytest.raises(ValidationError):
        BrandProfileBase.model_validate(
            {
                "typography": [
                    {
                        "role": "primary",
                        "family": "DM Sans",
                        "weights": [weight],
                        "casing": None,
                    }
                ]
            }
        )


def test_tenant_brand_assets_reject_unknown_fields() -> None:
    with pytest.raises(ValidationError):
        TenantBrandAssets.model_validate({"website_url": "example.com", "tagline": "Nope"})
