"""Regression tests for website-to-brand extraction helpers."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from framework.services.website_to_brand import (
    _extract_assets,
    _extract_main_text,
    _extract_response_text,
)

pytestmark = [pytest.mark.unit, pytest.mark.fast]


def test_extract_assets_resolves_relative_urls_and_prefers_logo_sources() -> None:
    html = """
    <html>
      <head>
        <link rel="shortcut icon" href="/assets/favicon.png">
        <link rel="apple-touch-icon" href="touch.png">
        <meta property="og:logo" content="//cdn.example.com/brand/og-logo.svg">
        <meta property="og:image" content="/fallback-og-image.png">
      </head>
      <body>
        <img class="site-logo" src="/images/header-logo.png" alt="Company logo">
      </body>
    </html>
    """

    assets = _extract_assets(html, "https://example.com/products/index.html")

    assert assets.favicon_url == "https://example.com/assets/favicon.png"
    assert assets.icon_url == "https://example.com/products/touch.png"
    assert assets.logo_url == "https://cdn.example.com/brand/og-logo.svg"


def test_extract_assets_falls_back_to_origin_favicon_and_og_image() -> None:
    html = """
    <html>
      <head>
        <meta property="og:image" content="/social-card.png">
      </head>
      <body>
        <img alt="hero" src="/hero.png">
      </body>
    </html>
    """

    assets = _extract_assets(html, "https://example.com/about/team")

    assert assets.favicon_url == "https://example.com/favicon.ico"
    assert assets.icon_url is None
    assert assets.logo_url == "https://example.com/social-card.png"


def test_extract_assets_ignores_empty_link_href_before_favicon_fallback() -> None:
    html = '<link rel="icon" href="   ">'

    assets = _extract_assets(html, "https://example.com/")

    assert assets.favicon_url == "https://example.com/favicon.ico"


def test_extract_main_text_falls_back_to_soup_and_caps_llm_input(monkeypatch: pytest.MonkeyPatch) -> None:
    def trafilatura_extract(html: str, *, include_comments: bool, include_tables: bool) -> None:
        assert html
        assert include_comments is False
        assert include_tables is False
        return None

    monkeypatch.setattr("framework.services.website_to_brand.trafilatura.extract", trafilatura_extract)
    long_body = "A" * 20_050
    html = f"<html><script>ignored()</script><body><h1>Welcome</h1><p>{long_body}</p></body></html>"

    text = _extract_main_text(html)

    assert text.startswith("Welcome ")
    assert len(text) == 20_000


def test_extract_response_text_handles_missing_litellm_message_shapes() -> None:
    assert _extract_response_text(SimpleNamespace(choices=[])) == ""
    assert _extract_response_text(SimpleNamespace(choices=[SimpleNamespace(message=None)])) == ""
    assert (
        _extract_response_text(SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=None))])) == ""
    )


def test_extract_response_text_returns_message_content() -> None:
    response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"company_name":"Acme"}'))])

    assert _extract_response_text(response) == '{"company_name":"Acme"}'
