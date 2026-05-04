"""Unit tests for the brand-autofill LLM schema and post-pass filter.

These cover the OpenAI strict-mode constraints (``pattern`` / ``format`` /
``default`` are unsupported), the recovery path for partial LLM responses
where one entry is malformed but others are well-formed, and a full
round-trip through ``_extract_profile_with_llm`` for the richer payload
shape (role-classified colors, blends, usage rules, typography, hierarchy).
"""

from __future__ import annotations

import json
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from framework.services.website_to_brand import (
    _BRAND_SUGGESTION_SCHEMA,
    _COLOR_BLEND_SCHEMA,
    _COLOR_BLEND_STOP_SCHEMA,
    _COLOR_ROLE_SCHEMA,
    _HIERARCHY_LEVEL_SCHEMA,
    _TYPOGRAPHY_STYLE_SCHEMA,
    BrandSuggestion,
    _extract_profile_with_llm,
)

pytestmark = pytest.mark.unit


_UNSUPPORTED_STRICT_KEYWORDS = ("pattern", "format", "default")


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


@pytest.mark.asyncio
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
        suggestion = await _extract_profile_with_llm("Acme is a company.", ["#81FBA5", "#0A0A0A", "#FF00AA"])

    assert isinstance(suggestion, BrandSuggestion)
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


@pytest.mark.asyncio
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
    # Malformed-hex and bogus-role colors dropped; the well-formed key survives.
    assert [c.hex for c in suggestion.colors] == ["#81FBA5"]
    # Bad blend has only one valid stop after filtering — discarded.
    assert [b.name for b in suggestion.color_blends] == ["Good Blend"]
    assert suggestion.color_usage_rules == ["Use brand key prominently."]
    assert [t.role for t in suggestion.typography] == ["primary"]
    assert [h.level for h in suggestion.hierarchy] == ["h1"]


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
