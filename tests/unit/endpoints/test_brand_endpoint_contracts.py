"""Exact-contract tests for Brand settings endpoint payload models."""

from __future__ import annotations

from pydantic import ValidationError
import pytest

from app.endpoints.brand_profile import BrandProfileBase
from app.endpoints.tenant_settings import TenantBrandAssets

pytestmark = pytest.mark.unit


def test_brand_profile_rejects_unknown_top_level_fields() -> None:
    with pytest.raises(ValidationError):
        BrandProfileBase.model_validate({"tagline": "We make things"})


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
