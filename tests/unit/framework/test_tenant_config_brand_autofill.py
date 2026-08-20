"""Unit tests for tenant brand autofill write guards."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

import pytest

from framework.services.tenant_config_service import _run_brand_autofill
from framework.services.website_to_brand import (
    BrandAssetSuggestion,
    BrandSuggestion,
    ColorRoleSuggestion,
    DesignTokensSuggestion,
    WebsiteSuggestion,
)

pytestmark = pytest.mark.unit


async def _run_autofill_with(
    *,
    suggestion: WebsiteSuggestion,
    current_profile: dict,
) -> AsyncMock:
    with (
        patch(
            "framework.services.website_to_brand.suggest_brand_profile_from_url",
            new=AsyncMock(return_value=suggestion),
        ),
        patch(
            "framework.services.brand_profile_service.get_brand_profile",
            new=AsyncMock(return_value=current_profile),
        ),
        patch("framework.services.brand_profile_service.update_brand_profile", new=AsyncMock()) as mock_update_profile,
        patch("framework.services.brand_profile_service.render_and_persist_brand_skill", new=AsyncMock()),
        patch(
            "framework.services.tenant_config_service.get_persisted_brand_assets",
            new=AsyncMock(
                return_value={
                    "website_url": "https://example.com/",
                    "favicon_url": None,
                    "logo_url": None,
                    "icon_url": None,
                }
            ),
        ),
        patch("framework.services.tenant_config_service.update_brand_assets", new=AsyncMock()),
    ):
        await _run_brand_autofill(None, "https://example.com/", "user-1")
    return mock_update_profile


@pytest.mark.asyncio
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
    assert fields["design_tokens"] == {"radius_px": [8], "spacing_px": [16], "shadow_tokens": []}
    assert "company_name" not in fields


@pytest.mark.asyncio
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
