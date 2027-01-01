"""Unit tests for the brand-autofill LLM schema and deterministic web enrichment.

These cover the OpenAI strict-mode constraints (``pattern`` / ``format`` /
``default`` are unsupported), the recovery path for partial LLM responses
where one entry is malformed but others are well-formed, and a full
round-trip through ``_extract_profile_with_llm`` for the richer payload
shape (role-classified colors, blends, usage rules, typography, hierarchy).
"""

from __future__ import annotations

import asyncio
import json
from typing import Any
from unittest.mock import AsyncMock, patch

import aiohttp
import pytest

from agentflow_core.first_party.brand.structured_data import extract_semantic_metadata
from agentflow_core.first_party.brand.website import (
    BrandLinkSuggestion,
    BrandSuggestion,
    CompanyInformation,
    DesignTokensSuggestion,
    TypographyStyleSuggestion,
    _company_name_from_url,
    _extract_assets,
    _extract_color_hexes,
    _extract_company_information,
    _extract_design_tokens,
    _extract_hero_image_url,
    _extract_profile_with_llm,
    _extract_site_links,
    _extract_stylesheet_hexes_from_texts,
    _extract_typography_hints,
    _fetch_linked_stylesheet_texts,
    _format_search_context,
    suggest_brand_profile_from_url,
)
from agentflow_core.first_party.brand.website_schema import (
    _BRAND_LINK_SCHEMA,
    _BRAND_SUGGESTION_SCHEMA,
    _COLOR_BLEND_SCHEMA,
    _COLOR_BLEND_STOP_SCHEMA,
    _COLOR_ROLE_SCHEMA,
    _DESIGN_TOKENS_SCHEMA,
    _HIERARCHY_LEVEL_SCHEMA,
    _TYPOGRAPHY_STYLE_SCHEMA,
)
from agentflow_core.security.url_safety import UnsafeUrlError
from tests.fixtures.tenant_model_policy import platform_model_policy, use_tenant_model_policy


@pytest.fixture(autouse=True)
def _mini_model_policy_for_test_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    use_tenant_model_policy(
        monkeypatch, platform_model_policy(enabled={"openai/gpt-5.4-mini"}), tenant_id="test-tenant"
    )


_UNSUPPORTED_STRICT_KEYWORDS = ("pattern", "format", "default")


def test_format_search_context_reads_canonical_web_citation() -> None:
    context = _format_search_context(
        {
            "type": "search_web_result",
            "query": "LangChain company profile",
            "provider": "perplexity",
            "recency": None,
            "published_after": None,
            "sources": [
                {
                    "index": 1,
                    "citation": {
                        "type": "web",
                        "url": "https://www.langchain.com/blog/own-your-intelligence",
                        "title": "Own Your Intelligence: The Key to Lasting AI Advantage",
                        "description": "LangChain explains why companies should own their agent systems.",
                    },
                },
                {"index": 2, "citation": {"type": "web", "url": "https://www.langchain.com/"}},
            ],
            "content_trust": "untrusted_web",
        }
    )

    assert context == (
        "Source: Own Your Intelligence: The Key to Lasting AI Advantage | "
        "https://www.langchain.com/blog/own-your-intelligence\n"
        "LangChain explains why companies should own their agent systems."
    )


def _walk_schema(node: Any):
    """Yield every dict node in a JSON-Schema-shaped tree."""
    if isinstance(node, dict):
        yield node
        for value in node.values():
            yield from _walk_schema(value)
    elif isinstance(node, list):
        for item in node:
            yield from _walk_schema(item)


def test_brand_schema_avoids_unsupported_strict_mode_keywords() -> None:
    """OpenAI strict structured-output 400s on ``pattern`` / ``format`` / ``default``.

    Embedding any of them anywhere in the schema tree breaks both the
    regenerate endpoint and the background autofill, so this guard sweeps
    every nested object.
    """
    schemas = (
        _BRAND_SUGGESTION_SCHEMA,
        _COLOR_ROLE_SCHEMA,
        _COLOR_BLEND_SCHEMA,
        _COLOR_BLEND_STOP_SCHEMA,
        _TYPOGRAPHY_STYLE_SCHEMA,
        _HIERARCHY_LEVEL_SCHEMA,
        _BRAND_LINK_SCHEMA,
        _DESIGN_TOKENS_SCHEMA,
    )
    for schema in schemas:
        for node in _walk_schema(schema):
            for keyword in _UNSUPPORTED_STRICT_KEYWORDS:
                assert keyword not in node, f"OpenAI strict mode rejects '{keyword}'; found in {node!r}"


def test_brand_schema_objects_use_additional_properties_false_and_complete_required() -> None:
    """Strict mode requires every property be ``required`` and ``additionalProperties: false``."""
    for schema in (
        _COLOR_ROLE_SCHEMA,
        _COLOR_BLEND_SCHEMA,
        _COLOR_BLEND_STOP_SCHEMA,
        _TYPOGRAPHY_STYLE_SCHEMA,
        _HIERARCHY_LEVEL_SCHEMA,
        _BRAND_LINK_SCHEMA,
        _DESIGN_TOKENS_SCHEMA,
    ):
        assert schema["additionalProperties"] is False
        assert set(schema["required"]) == set(schema["properties"].keys())


def test_brand_schema_top_level_keys_match_pydantic_fields() -> None:
    """Schema keys must mirror ``BrandSuggestion`` so the post-LLM round-trip works."""
    pydantic_fields = set(BrandSuggestion.model_fields.keys())
    schema_fields = set(_BRAND_SUGGESTION_SCHEMA.keys())
    assert pydantic_fields == schema_fields


def _fake_llm_response(payload: dict[str, Any]):
    class _Msg:
        content = json.dumps(payload)

    class _Choice:
        message = _Msg()

    class _Resp:
        choices = [_Choice()]

    return _Resp()


async def test_extract_profile_round_trips_richer_payload() -> None:
    """Well-formed LLM payload survives the sanitizer + Pydantic round-trip."""
    payload = {
        "company_name": "Acme",
        "overview": "Acme builds delightful things.",
        "colors": [
            {"role": "key", "name": "Brand Green", "hex": "#81FBA5", "description": None},
            {
                "role": "base",
                "name": "Black",
                "hex": "#0A0A0A",
                "description": "Use for body text.",
            },
            {"role": "accent", "name": "Bright Pink", "hex": "#FF00AA", "description": None},
        ],
        "color_blends": [
            {
                "name": "Brand Gradient",
                "stops": [
                    {"name": "Brand Green", "hex": "#81FBA5"},
                    {"name": "Bright Pink", "hex": "#FF00AA"},
                ],
            },
        ],
        "color_usage_rules": [
            "Use brand key as the dominant accent (60%).",
            "Reserve accents for callouts and chart series.",
        ],
        "typography": [
            {
                "role": "primary",
                "family": "DM Sans",
                "weights": ["400", "500", "700"],
                "casing": "normal",
            },
            {
                "role": "label",
                "family": "Fragment Mono",
                "weights": ["400"],
                "casing": "uppercase",
            },
        ],
        "hierarchy": [
            {"level": "h1", "family": "DM Sans", "weight": "700", "size_px": 48, "casing": "normal"},
            {"level": "body", "family": "DM Sans", "weight": "400", "size_px": 16, "casing": None},
        ],
    }

    with (
        patch("agentflow_core.first_party.brand.website.get_llm_service") as get_service,
        patch(
            "agentflow_core.first_party.brand.website.get_tenant_id",
            return_value="test-tenant",
        ),
    ):
        get_service.return_value.create_chat_completion = AsyncMock(return_value=_fake_llm_response(payload))
        suggestion = await _extract_profile_with_llm("Acme is a company.", ["#81FBA5", "#0A0A0A", "#FF00AA"])

    assert isinstance(suggestion, BrandSuggestion)
    request_kwargs = get_service.return_value.create_chat_completion.await_args.kwargs
    assert request_kwargs["model"] == "openai/gpt-5.4-mini"
    assert "temperature" not in request_kwargs
    assert request_kwargs["max_tokens"] == 4096
    assert suggestion.company_name == "Acme"
    assert [c.role for c in suggestion.colors] == ["key", "base", "accent"]
    assert [c.hex for c in suggestion.colors] == ["#81FBA5", "#0A0A0A", "#FF00AA"]
    assert suggestion.colors[1].description == "Use for body text."
    assert len(suggestion.color_blends) == 1
    assert suggestion.color_blends[0].name == "Brand Gradient"
    assert [s.hex for s in suggestion.color_blends[0].stops] == ["#81FBA5", "#FF00AA"]
    assert len(suggestion.color_usage_rules) == 2
    assert [t.role for t in suggestion.typography] == ["primary", "label"]
    assert suggestion.typography[0].weights == ["400", "500", "700"]
    assert [h.level for h in suggestion.hierarchy] == ["h1", "body"]
    assert suggestion.hierarchy[0].size_px == 48


async def test_extract_profile_drops_malformed_entries_keeps_valid() -> None:
    """One bad row shouldn't nuke the whole suggestion."""
    payload = {
        "company_name": "Acme",
        "overview": "Acme builds delightful things.",
        "colors": [
            {"role": "key", "name": "Brand Green", "hex": "#81FBA5", "description": None},
            {"role": "key", "name": "Bad Hex", "hex": "not-a-hex", "description": None},
            {"role": "bogus-role", "name": "Wrong Role", "hex": "#123456", "description": None},
            {"role": "accent", "name": "Short Hex", "hex": "#abc", "description": None},
        ],
        "color_blends": [
            {
                "name": "Bad Blend",
                "stops": [
                    {"name": "Only", "hex": "#112233"},
                    {"name": "Bad", "hex": "nope"},
                ],
            },
            {
                "name": "Good Blend",
                "stops": [
                    {"name": "Start", "hex": "#112233"},
                    {"name": "End", "hex": "#445566"},
                ],
            },
        ],
        "color_usage_rules": ["Use brand key prominently.", "", "  "],
        "typography": [
            {"role": "primary", "family": "DM Sans", "weights": ["400"], "casing": None},
            {"role": "label", "family": "Mono", "weights": [], "casing": None},
            {"role": "bogus", "family": "Foo", "weights": ["400"], "casing": None},
        ],
        "hierarchy": [
            {"level": "h1", "family": "DM Sans", "weight": "700", "size_px": 48, "casing": "normal"},
            {"level": "h99", "family": "DM Sans", "weight": "400", "size_px": 16, "casing": None},
        ],
    }

    with (
        patch("agentflow_core.first_party.brand.website.get_llm_service") as get_service,
        patch(
            "agentflow_core.first_party.brand.website.get_tenant_id",
            return_value="test-tenant",
        ),
    ):
        get_service.return_value.create_chat_completion = AsyncMock(return_value=_fake_llm_response(payload))
        suggestion = await _extract_profile_with_llm("Acme is a company.", ["#81FBA5"])

    assert isinstance(suggestion, BrandSuggestion)
    assert suggestion.company_name == "Acme"
    # Malformed-hex and bogus-role colors dropped; the well-formed key survives.
    assert [c.hex for c in suggestion.colors] == ["#81FBA5"]
    # Bad blend has only one valid stop after filtering — discarded.
    assert [b.name for b in suggestion.color_blends] == ["Good Blend"]
    assert suggestion.color_usage_rules == ["Use brand key prominently."]
    assert [t.role for t in suggestion.typography] == ["primary"]
    assert [h.level for h in suggestion.hierarchy] == ["h1"]


async def test_company_information_invokes_model_without_becoming_fallback() -> None:
    """Company information is sufficient LLM evidence even without page text."""
    payload = {
        "company_name": None,
        "overview": "Acme builds delightful things.",
        "colors": [],
        "color_blends": [],
        "color_usage_rules": [],
        "typography": [],
        "hierarchy": [],
    }

    with (
        patch("agentflow_core.first_party.brand.website.get_llm_service") as get_service,
        patch(
            "agentflow_core.first_party.brand.website.get_tenant_id",
            return_value="test-tenant",
        ),
    ):
        get_service.return_value.create_chat_completion = AsyncMock(return_value=_fake_llm_response(payload))
        suggestion = await _extract_profile_with_llm(
            "",
            [],
            company_information=CompanyInformation(
                source_url="https://www.acme.com/",
                domain="acme.com",
                company_name_candidate="Acme",
            ),
        )

    assert suggestion.company_name is None
    assert suggestion.overview == "Acme builds delightful things."
    messages = get_service.return_value.create_chat_completion.await_args.kwargs["messages"]
    assert "(page text unavailable)" in messages[1]["content"]
    assert '"source_url":"https://www.acme.com/"' in messages[1]["content"]
    assert '"domain":"acme.com"' in messages[1]["content"]
    assert '"company_name_candidate":"Acme"' in messages[1]["content"]


async def test_extract_profile_uses_typography_hints_when_llm_omits_typography() -> None:
    """Font evidence from HTML/CSS should survive when the LLM returns an empty typography list."""
    payload = {
        "company_name": "Acme",
        "overview": "Acme builds delightful things.",
        "colors": [],
        "color_blends": [],
        "color_usage_rules": [],
        "typography": [],
        "hierarchy": [],
    }
    hints = [
        TypographyStyleSuggestion(
            role="primary",
            family="Open Sans",
            weights=["300", "400", "700"],
            casing=None,
        )
    ]

    with (
        patch("agentflow_core.first_party.brand.website.get_llm_service") as get_service,
        patch(
            "agentflow_core.first_party.brand.website.get_tenant_id",
            return_value="test-tenant",
        ),
    ):
        get_service.return_value.create_chat_completion = AsyncMock(return_value=_fake_llm_response(payload))
        suggestion = await _extract_profile_with_llm(
            "Acme is a company.",
            [],
            typography_hints=hints,
        )

    assert suggestion.typography == hints


async def test_extract_profile_preserves_deterministic_web_enrichment_when_llm_omits_it() -> None:
    """Links, hero image, and CSS tokens should survive sparse LLM output."""
    payload = {
        "company_name": "Acme",
        "overview": "Acme builds delightful things.",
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
    tokens = DesignTokensSuggestion(radius_px=[8], spacing_px=[16], shadow_tokens=["0 1px 2px #000"])

    with (
        patch("agentflow_core.first_party.brand.website.get_llm_service") as get_service,
        patch(
            "agentflow_core.first_party.brand.website.get_tenant_id",
            return_value="test-tenant",
        ),
    ):
        get_service.return_value.create_chat_completion = AsyncMock(return_value=_fake_llm_response(payload))
        suggestion = await _extract_profile_with_llm(
            "Acme is a company.",
            [],
            social_links=[BrandLinkSuggestion(label="LinkedIn", url="https://linkedin.com/company/acme")],
            company_links=[BrandLinkSuggestion(label="About", url="https://acme.test/about")],
            hero_image_url="https://acme.test/hero.png",
            design_tokens=tokens,
        )

    assert [link.model_dump() for link in suggestion.social_links] == [
        {"label": "LinkedIn", "url": "https://linkedin.com/company/acme"},
    ]
    assert [link.model_dump() for link in suggestion.company_links] == [
        {"label": "About", "url": "https://acme.test/about"},
    ]
    assert suggestion.hero_image_url == "https://acme.test/hero.png"
    assert suggestion.design_tokens == tokens


async def test_extract_profile_uses_web_context_as_llm_input_when_page_text_is_empty() -> None:
    """Search context should let the structured call build identity fields when homepage text is thin."""
    payload = {
        "company_name": "Contoso",
        "overview": "Contoso helps customer success teams understand account health and revenue signals.",
        "colors": [],
        "color_blends": [],
        "color_usage_rules": [],
        "typography": [],
        "hierarchy": [],
    }

    with (
        patch("agentflow_core.first_party.brand.website.get_llm_service") as get_service,
        patch(
            "agentflow_core.first_party.brand.website.get_tenant_id",
            return_value="test-tenant",
        ),
    ):
        get_service.return_value.create_chat_completion = AsyncMock(return_value=_fake_llm_response(payload))
        suggestion = await _extract_profile_with_llm(
            "",
            [],
            web_context="Contoso is a customer success revenue intelligence platform for post-sales teams.",
        )

    assert suggestion.company_name == "Contoso"
    assert "customer success teams" in suggestion.overview
    messages = get_service.return_value.create_chat_completion.await_args.kwargs["messages"]
    assert "External web-search context for identity/overview/official links only" in messages[1]["content"]
    assert "customer success revenue intelligence" in messages[1]["content"]


async def test_extract_profile_returns_empty_on_non_json_body() -> None:
    """Garbled LLM output should degrade gracefully, not crash."""

    class _Msg:
        content = "not-json {"

    class _Choice:
        message = _Msg()

    class _Resp:
        choices = [_Choice()]

    with (
        patch("agentflow_core.first_party.brand.website.get_llm_service") as get_service,
        patch(
            "agentflow_core.first_party.brand.website.get_tenant_id",
            return_value="test-tenant",
        ),
    ):
        get_service.return_value.create_chat_completion = AsyncMock(return_value=_Resp())
        suggestion = await _extract_profile_with_llm(
            "Acme is a company.",
            [],
            company_information=CompanyInformation(
                source_url="https://acme.test/",
                domain="acme.test",
                company_name_candidate="Acme",
            ),
        )

    assert suggestion == BrandSuggestion()


# ---------------------------------------------------------------------------
# company information — deterministic website identity evidence
# ---------------------------------------------------------------------------


def test_extract_company_information_prefers_site_metadata() -> None:
    html = """
    <html>
      <head>
        <meta property="og:site_name" content="Acme Labs">
        <title>Customer Revenue Intelligence | Not The Pick</title>
      </head>
    </html>
    """

    information = _extract_company_information(html, "https://acme.example/")

    assert information == CompanyInformation(
        source_url="https://acme.example/",
        domain="acme.example",
        company_name_candidate="Acme Labs",
    )


def test_extract_company_information_prefers_schema_org_organization() -> None:
    html = """
    <html>
      <head>
        <meta property="og:site_name" content="Generic Landing Page">
        <script type="application/ld+json">
          {
            "@context": "https://schema.org",
            "@type": "Organization",
            "name": "Acme Robotics",
            "legalName": "Acme Robotics Inc."
          }
        </script>
      </head>
    </html>
    """
    metadata = extract_semantic_metadata(html, "https://acme-robotics.co.uk/")

    assert (
        _extract_company_information(
            html,
            "https://acme-robotics.co.uk/",
            semantic_metadata=metadata,
        ).company_name_candidate
        == "Acme Robotics"
    )


def test_extract_company_information_uses_title_segment_matching_domain() -> None:
    html = "<title>Customer Success Revenue Intelligence | Contoso</title>"

    assert _extract_company_information(html, "https://contoso.com/").company_name_candidate == "Contoso"


def test_extract_company_information_removes_logo_label_from_alt_text() -> None:
    html = '<title>Home</title><img class="header-logo" alt="Acme Labs Logo" src="/logo.svg">'

    assert _extract_company_information(html, "https://acme.example/").company_name_candidate == "Acme Labs"


def test_company_name_from_url_handles_public_and_private_suffixes() -> None:
    assert _company_name_from_url("https://www.example.co.uk/pricing") == "Example"
    assert _company_name_from_url("https://acme.webflow.io/") == "Acme"


def test_extract_typography_hints_from_webfont_and_css() -> None:
    html = """
    <html>
      <head>
        <link href="https://fonts.googleapis.com/css2?family=DM+Sans:wght@400;500;700&display=swap" rel="stylesheet">
        <script>WebFont.load({ google: { families: ["Open Sans:300,300italic,400,700"] } });</script>
        <style>.code { font-family: "Fragment Mono", monospace; }</style>
      </head>
    </html>
    """
    css = """
    @font-face { font-family: "Inter"; font-weight: 600; src: url(inter.woff2); }
    body { font-family: "DM Sans", Arial, sans-serif; }
    """

    result = _extract_typography_hints(html, [css])

    assert result[0].role == "primary"
    assert result[0].family == "DM Sans"
    assert result[0].weights == ["400", "500", "700"]
    assert result[1].role == "label"
    assert result[1].family == "Fragment Mono"


def test_extract_site_links_splits_social_and_company_links() -> None:
    html = """
    <a href="https://www.linkedin.com/company/contoso">LinkedIn</a>
    <a href="https://twitter.com/share?url=https://contoso.com">Share</a>
    <a href="/about">About Contoso</a>
    <a href="/security">Security</a>
    <a href="mailto:hello@contoso.com">Email</a>
    """

    social_links, company_links = _extract_site_links(html, "https://contoso.com/")

    assert [link.model_dump() for link in social_links] == [
        {"label": "LinkedIn", "url": "https://www.linkedin.com/company/contoso"},
    ]
    assert [link.label for link in company_links] == ["About Contoso", "Security"]
    assert [link.url for link in company_links] == ["https://contoso.com/about", "https://contoso.com/security"]


def test_extract_site_links_includes_schema_same_as_social_links() -> None:
    html = """
    <script type="application/ld+json">
      {
        "@context": "https://schema.org",
        "@type": "Organization",
        "name": "Contoso",
        "sameAs": [
          "https://www.linkedin.com/company/contoso",
          "https://twitter.com/share?url=https://contoso.com"
        ]
      }
    </script>
    <a href="https://www.instagram.com/contoso">Instagram</a>
    """
    metadata = extract_semantic_metadata(html, "https://contoso.com/")

    social_links, company_links = _extract_site_links(
        html,
        "https://contoso.com/",
        semantic_metadata=metadata,
    )

    assert [link.model_dump() for link in social_links] == [
        {"label": "LinkedIn", "url": "https://www.linkedin.com/company/contoso"},
        {"label": "Instagram", "url": "https://www.instagram.com/contoso"},
    ]
    assert company_links == []


def test_extract_site_links_filters_share_actions_without_false_positive_profile_paths() -> None:
    html = """
    <a href="https://www.linkedin.com/company/sharepoint">LinkedIn SharePoint</a>
    <a href="https://x.com/sweettweet">X SweetTweet</a>
    <a href="https://twitter.com/intent/tweet?url=https://contoso.com">Tweet this</a>
    <a href="https://www.linkedin.com/shareArticle?url=https://contoso.com">Share Article</a>
    <a href="https://www.facebook.com/sharer.php?u=https://contoso.com">Facebook Share</a>
    """

    social_links, company_links = _extract_site_links(html, "https://contoso.com/")

    assert [link.model_dump() for link in social_links] == [
        {"label": "LinkedIn", "url": "https://www.linkedin.com/company/sharepoint"},
        {"label": "X", "url": "https://x.com/sweettweet"},
    ]
    assert company_links == []


def test_extract_hero_image_prefers_og_image_and_does_not_use_logo() -> None:
    html = """
    <meta property="og:image" content="/share-card.png">
    <img alt="Contoso logo" src="/logo.svg">
    <section class="hero"><img src="/hero.png"></section>
    """

    assert _extract_hero_image_url(html, "https://contoso.com/") == "https://contoso.com/share-card.png"


def test_extract_hero_image_uses_schema_image_when_open_graph_is_missing() -> None:
    html = """
    <script type="application/ld+json">
      {
        "@context": "https://schema.org",
        "@type": "Organization",
        "name": "Contoso",
        "logo": "/logo.svg",
        "image": { "url": "/hero.png" }
      }
    </script>
    """
    metadata = extract_semantic_metadata(html, "https://contoso.com/")

    assert (
        _extract_hero_image_url(
            html,
            "https://contoso.com/",
            semantic_metadata=metadata,
        )
        == "https://contoso.com/hero.png"
    )


def test_extract_assets_ignores_non_http_logo_and_icon_urls() -> None:
    html = """
    <link rel="icon" href="data:image/png;base64,abc">
    <meta property="og:logo" content="javascript:alert(1)">
    <img alt="Contoso logo" src="/logo.svg">
    """

    assets = _extract_assets(html, "https://contoso.com/")

    assert assets.favicon_url == "https://contoso.com/favicon.ico"
    assert assets.logo_url == "https://contoso.com/logo.svg"


def test_extract_design_tokens_from_css() -> None:
    html = """
    <style>
      :root {
        --radius-sm: 4px;
        --radius-lg: 0.75rem;
        --space-2: 8px;
        --shadow-card: 0 1px 2px rgb(0 0 0 / 0.12);
      }
      .card { border-radius: 16px; gap: 24px; }
    </style>
    """
    css = ".panel { --spacing-xl: 2rem; box-shadow: 0 12px 24px rgba(0,0,0,0.16); }"

    tokens = _extract_design_tokens(html, [css])

    assert tokens == DesignTokensSuggestion(
        radius_px=[4, 12, 16],
        spacing_px=[8, 24, 32],
        shadow_tokens=[
            "0 1px 2px rgb(0 0 0 / 0.12)",
            "0 12px 24px rgba(0,0,0,0.16)",
        ],
    )


def test_extract_design_tokens_from_nested_css_rules() -> None:
    css = """
    @media (min-width: 768px) {
      .card { --radius-panel: 1rem; gap: 2rem; }
    }
    """

    tokens = _extract_design_tokens("<html></html>", [css])

    assert tokens.radius_px == [16]
    assert tokens.spacing_px == [32]


def test_extract_design_tokens_ignores_text_spacing_properties() -> None:
    css = """
    .type {
      letter-spacing: 1px;
      word-spacing: 2px;
      --letter-spacing-tight: 1px;
      --background-gap: 4px;
      --navigation-gap: 8px;
      --border-radius-spacing: 12px;
      --sidebar-radius-animation: 14px;
      --space-md: 16px;
      gap: 24px;
    }
    """

    tokens = _extract_design_tokens("<html></html>", [css])

    assert tokens.radius_px == []
    assert tokens.spacing_px == [16, 24]


def test_extract_design_tokens_caps_shadow_tokens() -> None:
    css = "\n".join(f".shadow-{index} {{ box-shadow: 0 {index}px {index + 1}px #000; }}" for index in range(10))

    tokens = _extract_design_tokens("<html></html>", [css])

    assert tokens.shadow_tokens == [f"0 {index}px {index + 1}px #000" for index in range(8)]


async def test_suggest_brand_profile_passes_website_identity_without_forcing_company_name() -> None:
    """The full sweep gives identity evidence to the model without overriding its output."""
    html = """
    <html>
      <head>
        <title>Contoso - Customer Success Revenue Intelligence</title>
        <meta name="description" content="Customer success insights.">
      </head>
      <body>Customer Success Ops and Revenue Intelligence Platform</body>
    </html>
    """

    async def fake_fetch(_session: Any, _url: str, **_kwargs: Any) -> _FakeResponse:
        return _FakeResponse(html, "https://contoso.com/")

    with (
        patch(
            "agentflow_core.first_party.brand.website.assert_url_fetch_allowed",
            new=AsyncMock(return_value="https://contoso.com/"),
        ),
        patch("agentflow_core.first_party.brand.website.fetch_text_with_safe_redirects", side_effect=fake_fetch),
        patch(
            "agentflow_core.integrations.web_search_client.search_web_text",
            new=AsyncMock(return_value={"sources": []}),
        ),
        patch(
            "agentflow_core.first_party.brand.website.get_llm_service",
        ) as get_service,
        patch(
            "agentflow_core.first_party.brand.website.get_tenant_id",
            return_value="test-tenant",
        ),
    ):
        get_service.return_value.create_chat_completion = AsyncMock(
            return_value=_fake_llm_response(
                {
                    "company_name": None,
                    "overview": "Contoso helps customer success teams understand revenue signals.",
                    "colors": [],
                    "color_blends": [],
                    "color_usage_rules": [],
                    "typography": [],
                    "hierarchy": [],
                }
            )
        )
        suggestion = await suggest_brand_profile_from_url("https://contoso.com/")

    assert suggestion.profile.company_name is None
    messages = get_service.return_value.create_chat_completion.await_args.kwargs["messages"]
    assert '"source_url":"https://contoso.com/"' in messages[1]["content"]
    assert '"domain":"contoso.com"' in messages[1]["content"]
    assert '"company_name_candidate":"Contoso"' in messages[1]["content"]


async def test_suggest_brand_profile_passes_typography_hints_from_page_and_stylesheet() -> None:
    """The full scrape path should pass font evidence to the LLM call."""
    html = """
    <html>
      <head>
        <title>Contoso - Customer Success Revenue Intelligence</title>
        <meta property="og:image" content="/hero.png">
        <link rel="stylesheet" href="/site.css">
        <script>WebFont.load({ google: { families: ["Open Sans:300,400,700"] } });</script>
      </head>
      <body>
        <a href="https://www.linkedin.com/company/contoso">LinkedIn</a>
        <a href="/about">About Contoso</a>
        Customer Success Ops and Revenue Intelligence Platform
      </body>
    </html>
    """

    import io

    from PIL import Image

    from agentflow_core.security.url_safety import SafeUrlFetchResult

    async def fake_fetch(_session: Any, url: str, **_kwargs: Any) -> _FakeResponse | SafeUrlFetchResult:
        if url.endswith("hero.png"):
            buffer = io.BytesIO()
            Image.new("RGB", (32, 32), "red").save(buffer, "PNG")
            return SafeUrlFetchResult(
                url=url, status=200, headers={"content-type": "image/png"}, body=buffer.getvalue(), text=""
            )
        if url.endswith("site.css"):
            return _FakeResponse(
                'body { font-family: "Open Sans", sans-serif; --radius-md: 8px; --space-4: 16px; }',
                url,
            )
        return _FakeResponse(html, "https://contoso.com/")

    with (
        patch("agentflow_core.first_party.brand.website.supports_vision", return_value=True),
        patch(
            "agentflow_core.first_party.brand.website.assert_url_fetch_allowed",
            new=AsyncMock(return_value="https://contoso.com/"),
        ),
        patch("agentflow_core.first_party.brand.website.fetch_text_with_safe_redirects", side_effect=fake_fetch),
        patch(
            "agentflow_core.integrations.web_search_client.search_web_text",
            new=AsyncMock(return_value={"sources": []}),
        ),
        patch("agentflow_core.first_party.brand.website.get_llm_service") as get_service,
        patch("agentflow_core.first_party.brand.website.get_tenant_id", return_value="test-tenant"),
    ):
        get_service.return_value.create_chat_completion = AsyncMock(
            return_value=_fake_llm_response({"design_tokens": {"visual_observation": "Solid red field"}})
        )
        suggestion = await suggest_brand_profile_from_url("https://contoso.com/")

    assert "Image analysis — Solid red field" in suggestion.profile.design_tokens.website_samples
    parts = get_service.return_value.create_chat_completion.await_args.kwargs["messages"][1]["content"]
    assert parts[1]["image_url"]["url"].startswith("data:image/")
    prompt = parts[0]["text"]
    assert "Typography hints from HTML/CSS:\n- Open Sans: role=" in prompt
    assert "weights=300, 400, 700" in prompt
    assert "- Social: LinkedIn — https://www.linkedin.com/company/contoso" in prompt
    assert "- Company: About Contoso — " in prompt
    assert "Hero image candidate from website metadata/HTML:\nhttps://contoso.com/hero.png" in prompt
    design_tokens = json.loads(prompt.split("CSS design token hints:\n", 1)[1].splitlines()[0])
    assert design_tokens["radius_px"] == [8]
    assert design_tokens["spacing_px"] == [16]


async def test_suggest_brand_profile_passes_search_context_to_llm() -> None:
    """The full scrape path should enrich the LLM call with optional search_web context."""
    html = """
    <html>
      <head><title>Contoso - Customer Success Revenue Intelligence</title></head>
      <body>Customer Success Ops and Revenue Intelligence Platform</body>
    </html>
    """

    async def fake_fetch(_session: Any, _url: str, **_kwargs: Any) -> _FakeResponse:
        return _FakeResponse(html, "https://contoso.com/")

    with (
        patch(
            "agentflow_core.first_party.brand.website.assert_url_fetch_allowed",
            new=AsyncMock(return_value="https://contoso.com/"),
        ),
        patch("agentflow_core.first_party.brand.website.fetch_text_with_safe_redirects", side_effect=fake_fetch),
        patch(
            "agentflow_core.integrations.web_search_client.search_web_text",
            new=AsyncMock(
                return_value={
                    "sources": [
                        {
                            "citation": {
                                "title": "Contoso",
                                "url": "https://news.example/contoso",
                                "description": "Search says Contoso helps post-sales teams.",
                            }
                        }
                    ]
                }
            ),
        ) as mock_search,
        patch("agentflow_core.first_party.brand.website.get_llm_service") as get_service,
        patch("agentflow_core.first_party.brand.website.get_tenant_id", return_value="test-tenant"),
    ):
        get_service.return_value.create_chat_completion = AsyncMock(
            return_value=_fake_llm_response({"company_name": "Contoso"})
        )
        await suggest_brand_profile_from_url("https://contoso.com/")

    query = mock_search.await_args.kwargs["query"]
    assert query.startswith(
        "Find the company profile for Contoso. Official website: https://contoso.com/. Domain: contoso.com. "
    )
    prompt = get_service.return_value.create_chat_completion.await_args.kwargs["messages"][1]["content"]
    assert (
        "External web-search context for identity/overview/official links only:\n"
        "Source: Contoso | https://news.example/contoso\nSearch says Contoso helps post-sales teams."
    ) in prompt


# ---------------------------------------------------------------------------
# _extract_color_hexes — hex + rgb()/rgba() coverage
# ---------------------------------------------------------------------------


def test_extract_color_hexes_picks_up_long_and_short_hex() -> None:
    """Both ``#RRGGBB`` and ``#RGB`` shorthand surface, normalised to 7 chars."""
    html = "<style>a{color:#FF00AA}b{color:#abc}</style>"
    result = _extract_color_hexes(html)
    assert "#ff00aa" in result
    # ``#abc`` expands to ``#aabbcc``
    assert "#aabbcc" in result


def test_extract_color_hexes_picks_up_rgb_and_rgba() -> None:
    """Modern CSS often uses ``rgb()`` / ``rgba()`` instead of hex.

    Without this the LLM gets nothing on sites that style via Tailwind
    or any post-2023 design system whose output is RGB.
    """
    html = """
    <style>
      .a { color: rgb(81, 251, 165); }
      .b { background: rgba(255, 0, 170, 0.4); }
      .c { border-color: rgb(0 128 255); }
    </style>
    """
    result = _extract_color_hexes(html)
    assert "#51fba5" in result
    assert "#ff00aa" in result
    assert "#0080ff" in result


def test_extract_color_hexes_drops_invalid_rgb_values() -> None:
    """Out-of-range channel values (``rgb(300, 0, 0)``) are skipped, not clamped."""
    html = "<style>a{color:rgb(300, 0, 0)}b{color:rgb(10, 20, 30)}</style>"
    result = _extract_color_hexes(html)
    assert "#0a141e" in result
    # 300 isn't a valid channel value — clamping to 255 would silently
    # change the intended color, so we drop the entry.
    assert not any(value.startswith("#ff") and value != "#ffffff" for value in result if "ff00" in value)


def test_extract_color_hexes_dedupes_and_preserves_first_seen_order() -> None:
    """Same color via hex + rgb() collapses to one entry; order is stable."""
    html = "<style>a{color:#51FBA5}b{color:rgb(81, 251, 165)}c{color:#000000}</style>"
    result = _extract_color_hexes(html)
    assert result.index("#51fba5") < result.index("#000000")
    assert result.count("#51fba5") == 1


def test_extract_color_hexes_keeps_source_order_when_rgb_precedes_hex() -> None:
    """rgb() value preceding hex literal must keep its earlier position.

    Walking each regex to completion in turn would put every hex before
    every rgb() regardless of source position, breaking the LLM's
    "first-seen order" prioritisation when modern Tailwind / CSS-in-JS
    sites style with rgb() and only contain hex from third-party resets.
    """
    html = "<style>.brand{color:rgb(81, 251, 165)}.reset{color:#000000}</style>"
    result = _extract_color_hexes(html)
    assert result.index("#51fba5") < result.index("#000000")


# ---------------------------------------------------------------------------
# stylesheet fetching + color extraction — fan-out, dedupe, cap, error paths
# ---------------------------------------------------------------------------


class _FakeResponse:
    def __init__(self, text: str, url: str = "") -> None:
        self.text = text
        self.url = url


async def test_fetch_linked_stylesheet_texts_resolves_relative_urls_and_extracts_colors() -> None:
    """Linked ``<link rel=stylesheet>`` URLs are resolved against ``base_url``.

    A site can ship per-route splits at ``/static/x.css``; without
    ``urljoin`` resolution the SSRF-safe fetcher would 400 on the bare
    relative path.
    """
    html = (
        "<html><head>"
        '<link rel="stylesheet" href="/static/main.css">'
        '<link rel="stylesheet" href="https://cdn.example.com/theme.css">'
        "</head></html>"
    )
    fetched: list[str] = []

    async def fake_fetch(_session: Any, url: str, **_kwargs: Any) -> _FakeResponse:
        fetched.append(url)
        if url.endswith("main.css"):
            return _FakeResponse(".a{color:rgb(81,251,165)}")
        return _FakeResponse(".b{color:#ff00aa}")

    with patch("agentflow_core.first_party.brand.website.fetch_text_with_safe_redirects", side_effect=fake_fetch):
        stylesheet_texts = await _fetch_linked_stylesheet_texts(
            html=html,
            base_url="https://example.com/",
        )
    result = _extract_stylesheet_hexes_from_texts(stylesheet_texts, existing=set(), remaining=10)

    assert sorted(fetched) == [
        "https://cdn.example.com/theme.css",
        "https://example.com/static/main.css",
    ]
    assert "#51fba5" in result
    assert "#ff00aa" in result


async def test_extract_stylesheet_hexes_from_texts_dedupes_against_existing_and_caps_remaining() -> None:
    """Hexes already collected from inline CSS aren't surfaced twice; the
    ``remaining`` budget caps the returned list."""
    result = _extract_stylesheet_hexes_from_texts(
        ["a{color:#111111}b{color:#222222}c{color:#333333}d{color:#444444}"],
        existing={"#111111"},
        remaining=2,
    )

    # ``#111111`` is in ``existing`` so it's filtered; the remaining budget
    # of 2 then caps the result to the next two distinct hexes in source order.
    assert result == ["#222222", "#333333"]


async def test_fetch_linked_stylesheet_texts_skips_failures_without_aborting() -> None:
    """``UnsafeUrlError`` / ``aiohttp.ClientError`` / ``asyncio.TimeoutError``
    on one stylesheet must not strand colors from the others.

    Each fetch returns ``None`` on those four expected failure shapes so
    the gather aggregate keeps the survivors.
    """
    html = (
        '<link rel="stylesheet" href="https://blocked.internal/admin.css">'
        '<link rel="stylesheet" href="https://slow.example.com/big.css">'
        '<link rel="stylesheet" href="https://example.com/ok.css">'
    )

    async def fake_fetch(_session: Any, url: str, **_kwargs: Any) -> _FakeResponse:
        if "blocked" in url:
            raise UnsafeUrlError("loopback target")
        if "slow" in url:
            raise asyncio.TimeoutError
        if "ok" in url:
            return _FakeResponse(".a{color:#abcdef}")
        raise aiohttp.ClientError("unexpected url")

    with patch("agentflow_core.first_party.brand.website.fetch_text_with_safe_redirects", side_effect=fake_fetch):
        stylesheet_texts = await _fetch_linked_stylesheet_texts(
            html=html,
            base_url="https://example.com/",
        )
    result = _extract_stylesheet_hexes_from_texts(stylesheet_texts, existing=set(), remaining=10)

    assert result == ["#abcdef"]


async def test_fetch_linked_stylesheet_texts_returns_empty_when_no_links() -> None:
    """Pages without ``<link rel=stylesheet>`` short-circuit without fetching."""
    html = "<html><head><style>.x{color:#f0f0f0}</style></head></html>"

    with patch(
        "agentflow_core.first_party.brand.website.fetch_text_with_safe_redirects",
        new_callable=AsyncMock,
    ) as mock_fetch:
        result = await _fetch_linked_stylesheet_texts(
            html=html,
            base_url="https://example.com/",
        )

    mock_fetch.assert_not_called()
    assert result == []


def test_visual_evidence_preserves_composition_and_real_assets():
    from agentflow_core.first_party.brand.website import _website_samples

    html = (
        """<main><h1 class="display">Title</h1><img src="icon.png"><img src="/field.jpg" alt="Orchard">"""
        + "".join(f'<p style="font-size:{i}px">test</p>' for i in range(10))
        + '<div class="grid"></div></main>'
    )
    css = (
        ":root{--headline:4rem}.display{font-size:var(--headline);line-height:1.1}"
        ".grid{display:grid;gap:2rem;grid-template-columns:1fr 2fr}"
    )
    samples = _website_samples(html, "https://example.org/", [css])
    assert "Image Orchard https://example.org/field.jpg" in samples
    assert not any("icon.png" in s for s in samples)
    assert any("font-size: 4rem" in s and "line-height: 1.1" in s for s in samples)
    assert any("grid-template-columns: 1fr 2fr" in s for s in samples)


def test_media_library_only_includes_first_party_distinct_visible_images():
    from agentflow_core.first_party.brand.website import _website_images

    images = _website_images(
        """<img src="/field.jpg" alt="Orchard"><img src="/field.jpg">
        <img src="/tracking.png"><img src="/hidden.png" height="1">
        <img src="https://other.org/example.jpg"><img src="/hero.jpg">""",
        "https://example.org/",
        "https://example.org/logo.png",
        "https://example.org/hero.jpg",
    )
    assert [(i.label, i.url) for i in images] == [
        ("Logo", "https://example.org/logo.png"),
        ("Orchard", "https://example.org/field.jpg"),
    ]
