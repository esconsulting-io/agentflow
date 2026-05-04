"""Unit tests for the brand-autofill LLM schema and post-pass filter.

These cover the OpenAI strict-mode constraint (``pattern`` is unsupported)
and the recovery path for partial LLM responses where one color is
malformed but others are well-formed.
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from framework.services.website_to_brand import (
    _BRAND_SUGGESTION_SCHEMA,
    _COLOR_TOKEN_SCHEMA,
    BrandSuggestion,
    _extract_profile_with_llm,
)

pytestmark = pytest.mark.unit


def test_color_token_schema_has_no_pattern_keyword() -> None:
    """OpenAI strict structured-output rejects ``pattern``.

    Embedding it in the schema 400s the call. The Pydantic
    ``ColorTokenSuggestion.hex`` validator enforces format post-call;
    the schema only constrains shape (string + required keys).
    """
    assert "pattern" not in _COLOR_TOKEN_SCHEMA["properties"]["hex"]
    # Both color arrays reuse the shared schema, so checking the singleton
    # covers ``primary_colors`` and ``accent_colors``.
    assert _BRAND_SUGGESTION_SCHEMA["primary_colors"]["items"] is _COLOR_TOKEN_SCHEMA
    assert _BRAND_SUGGESTION_SCHEMA["accent_colors"]["items"] is _COLOR_TOKEN_SCHEMA


def _fake_llm_response(payload: dict[str, Any]):
    class _Msg:
        content = json.dumps(payload)

    class _Choice:
        message = _Msg()

    class _Resp:
        choices = [_Choice()]

    return _Resp()


@pytest.mark.asyncio
async def test_extract_profile_drops_malformed_hex_keeps_valid() -> None:
    """One bad hex shouldn't nuke the whole color list."""
    payload = {
        "company_name": "Acme",
        "overview": "Acme builds delightful things.",
        "primary_colors": [
            {"name": "Brand Green", "hex": "#81FBA5"},
            {"name": "Bad Hex", "hex": "not-a-hex"},
        ],
        "accent_colors": [
            {"name": "Short Hex", "hex": "#abc"},  # 3-char, fails strict 7-char
            {"name": "Brand Pink", "hex": "#FF00AA"},
        ],
    }

    with (
        patch("framework.services.website_to_brand.LiteLLMService") as mock_service_cls,
        patch(
            "framework.services.website_to_brand.get_tenant_id",
            return_value="test-tenant",
        ),
        patch(
            "config.settings.DEFAULT_TITLE_LLM_MODEL",
            "openai/gpt-5.4",
            create=True,
        ),
    ):
        mock_service_cls.return_value.create_chat_completion = AsyncMock(return_value=_fake_llm_response(payload))
        suggestion = await _extract_profile_with_llm("Acme is a company.", ["#81FBA5"])

    assert isinstance(suggestion, BrandSuggestion)
    assert suggestion.company_name == "Acme"
    assert [c.hex for c in suggestion.primary_colors] == ["#81FBA5"]
    assert [c.hex for c in suggestion.accent_colors] == ["#FF00AA"]


@pytest.mark.asyncio
async def test_extract_profile_returns_empty_on_non_json_body() -> None:
    """Garbled LLM output should degrade gracefully, not crash."""

    class _Msg:
        content = "not-json {"

    class _Choice:
        message = _Msg()

    class _Resp:
        choices = [_Choice()]

    with (
        patch("framework.services.website_to_brand.LiteLLMService") as mock_service_cls,
        patch(
            "framework.services.website_to_brand.get_tenant_id",
            return_value="test-tenant",
        ),
        patch(
            "config.settings.DEFAULT_TITLE_LLM_MODEL",
            "openai/gpt-5.4",
            create=True,
        ),
    ):
        mock_service_cls.return_value.create_chat_completion = AsyncMock(return_value=_Resp())
        suggestion = await _extract_profile_with_llm("Acme is a company.", [])

    assert suggestion == BrandSuggestion()
