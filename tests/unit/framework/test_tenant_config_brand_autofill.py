"""Unit tests for tenant brand autofill write guards."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from agentflow_core.first_party.brand.assets import _run_brand_autofill
from agentflow_core.first_party.brand.website import (
    BrandAssetSuggestion,
    BrandSuggestion,
    ColorRoleSuggestion,
    DesignTokensSuggestion,
    WebsiteSuggestion,
)


async def _run_autofill_with(
    *,
    suggestion: WebsiteSuggestion,
    current_profile: dict,
) -> AsyncMock:
    with (
        patch(
            "agentflow_core.first_party.brand.assets.suggest_brand_profile_from_url",
            new=AsyncMock(return_value=suggestion),
        ),
        patch(
            "agentflow_core.first_party.brand.assets.get_persisted_brand_profile",
            new=AsyncMock(return_value=current_profile),
        ),
        patch("agentflow_core.first_party.brand.assets.update_brand_profile", new=AsyncMock()) as mock_update_profile,
        patch("agentflow_core.first_party.brand.assets.render_and_persist_brand_skill", new=AsyncMock()),
        patch(
            "agentflow_core.first_party.brand.assets.get_persisted_brand_assets",
            new=AsyncMock(
                return_value={
                    "website_url": "https://example.com/",
                    "favicon_url": None,
                    "logo_url": None,
                    "icon_url": None,
                }
            ),
        ),
        patch("agentflow_core.first_party.brand.assets.update_brand_assets", new=AsyncMock()),
    ):
        await _run_brand_autofill(None, "https://example.com/", "user-1")
    return mock_update_profile


async def test_brand_autofill_only_writes_empty_profile_fields() -> None:
    """A manually entered company_name should not block or be overwritten by autofill."""
    suggestion = WebsiteSuggestion(
        profile=BrandSuggestion(
            company_name="LLM Name",
            overview="Generated overview.",
            colors=[ColorRoleSuggestion(role="key", name="Brand Blue", hex="#1F2AFF")],
            design_tokens=DesignTokensSuggestion(radius_px=[8], spacing_px=[16], shadow_tokens=[]),
        ),
        assets=BrandAssetSuggestion(favicon_url="https://example.com/favicon.ico"),
        source_url="https://example.com/",
    )
    current_profile = {
        "company_name": "Manual Name",
        "overview": None,
        "colors": [],
        "color_blends": [],
        "color_usage_rules": [],
        "typography": [],
        "hierarchy": [],
        "social_links": [],
        "company_links": [],
        "hero_image_url": None,
        "design_tokens": {"radius_px": [], "spacing_px": [], "shadow_tokens": []},
    }

    mock_update_profile = await _run_autofill_with(suggestion=suggestion, current_profile=current_profile)

    fields = mock_update_profile.await_args.args[0]
    assert fields["overview"] == "Generated overview."
    assert fields["colors"] == [{"role": "key", "name": "Brand Blue", "hex": "#1F2AFF", "description": None}]
    assert fields["design_tokens"] == {
        "radius_px": [8],
        "spacing_px": [16],
        "shadow_tokens": [],
        "website_samples": [],
        "website_images": [],
    }
    assert "company_name" not in fields


async def test_brand_autofill_treats_whitespace_values_as_empty() -> None:
    suggestion = WebsiteSuggestion(
        profile=BrandSuggestion(company_name="LLM Name", overview="Generated overview."),
        assets=BrandAssetSuggestion(),
        source_url="https://example.com/",
    )
    current_profile = {
        "company_name": "   ",
        "overview": " \n ",
        "colors": [],
        "color_blends": [],
        "color_usage_rules": [],
        "typography": [],
        "hierarchy": [],
        "social_links": [],
        "company_links": [],
        "hero_image_url": None,
        "design_tokens": {"radius_px": [], "spacing_px": [], "shadow_tokens": []},
    }

    mock_update_profile = await _run_autofill_with(suggestion=suggestion, current_profile=current_profile)

    fields = mock_update_profile.await_args.args[0]
    assert fields["company_name"] == "LLM Name"
    assert fields["overview"] == "Generated overview."
