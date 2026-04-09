"""Tests for pure-logic utility modules."""

import json
from datetime import datetime, timezone

import pytest

from framework.utils.datetime_utils import utc_now_naive
from framework.utils.icon_resolver import IconResolver
from framework.utils.salesforce_links import build_salesforce_record_url
from framework.utils.serialization import cleanup_json_response, safe_json_loads

# ── cleanup_json_response ──


class TestCleanupJsonResponse:
    def test_plain_json_unchanged(self):
        assert cleanup_json_response('{"a": 1}') == '{"a": 1}'

    def test_strips_whitespace(self):
        assert cleanup_json_response('  {"a": 1}  ') == '{"a": 1}'

    def test_strips_json_code_fence(self):
        raw = '```json\n{"key": "value"}\n```'
        assert cleanup_json_response(raw) == '{"key": "value"}'

    def test_strips_plain_code_fence(self):
        raw = '```\n{"key": "value"}\n```'
        assert cleanup_json_response(raw) == '{"key": "value"}'

    def test_strips_code_fence_with_language_tag(self):
        raw = "```JSON\n[1, 2, 3]\n```"
        assert cleanup_json_response(raw) == "[1, 2, 3]"

    def test_nested_json_preserved(self):
        nested = '{"outer": {"inner": [1, 2]}}'
        assert cleanup_json_response(nested) == nested

    def test_code_fence_with_inner_whitespace(self):
        raw = '```json\n  {"a": 1}  \n```'
        assert cleanup_json_response(raw) == '{"a": 1}'

    def test_empty_string(self):
        assert cleanup_json_response("") == ""

    def test_whitespace_only(self):
        assert cleanup_json_response("   \n  ") == ""

    def test_non_fenced_backticks_untouched(self):
        raw = '`not fenced` {"a": 1}'
        assert cleanup_json_response(raw) == raw.strip()

    def test_incomplete_fence_untouched(self):
        raw = '```json\n{"a": 1}'
        assert cleanup_json_response(raw) == raw.strip()

    def test_multiline_json_in_fence(self):
        raw = '```json\n{\n  "a": 1,\n  "b": 2\n}\n```'
        result = cleanup_json_response(raw)
        parsed = json.loads(result)
        assert parsed == {"a": 1, "b": 2}


# ── safe_json_loads ──


class TestSafeJsonLoads:
    def test_valid_json_object(self):
        assert safe_json_loads('{"a": 1}') == {"a": 1}

    def test_valid_json_array(self):
        assert safe_json_loads("[1, 2, 3]") == [1, 2, 3]

    def test_valid_json_string(self):
        assert safe_json_loads('"hello"') == "hello"

    def test_valid_json_number(self):
        assert safe_json_loads("42") == 42

    def test_invalid_json_returns_original_string(self):
        bad = "not json at all"
        assert safe_json_loads(bad) == bad

    def test_invalid_json_with_explicit_fallback(self):
        assert safe_json_loads("bad", fallback={"default": True}) == {"default": True}

    def test_non_string_input_returned_as_is(self):
        assert safe_json_loads(42) == 42
        assert safe_json_loads(None) is None
        assert safe_json_loads([1, 2]) == [1, 2]
        assert safe_json_loads({"k": "v"}) == {"k": "v"}

    def test_json_inside_code_fence(self):
        raw = '```json\n{"key": "value"}\n```'
        assert safe_json_loads(raw) == {"key": "value"}

    def test_json_with_surrounding_whitespace(self):
        assert safe_json_loads('  {"a": 1}  ') == {"a": 1}

    def test_empty_string_returns_fallback(self):
        assert safe_json_loads("", fallback="fb") == "fb"

    def test_empty_string_default_fallback_is_original(self):
        assert safe_json_loads("") == ""

    def test_context_does_not_affect_result(self):
        assert safe_json_loads('{"a": 1}', context="test_ctx") == {"a": 1}
        assert safe_json_loads("bad", context="test_ctx") == "bad"

    def test_nested_json_parsed(self):
        raw = '{"outer": {"inner": [1, 2, 3]}}'
        result = safe_json_loads(raw)
        assert result["outer"]["inner"] == [1, 2, 3]

    def test_malformed_json_missing_closing_brace(self):
        bad = '{"a": 1'
        assert safe_json_loads(bad) == bad


# ── build_salesforce_record_url ──


class TestBuildSalesforceRecordUrl:
    def test_basic_url_18_char_id(self):
        url = build_salesforce_record_url("https://myorg.salesforce.com", "001xx000003DGb2AAG")
        assert url == "https://myorg.salesforce.com/001xx000003DGb2AAG"

    def test_trailing_slash_normalized(self):
        url = build_salesforce_record_url("https://myorg.salesforce.com/", "001xx000003DGb2AAG")
        assert url == "https://myorg.salesforce.com/001xx000003DGb2AAG"

    def test_15_char_id(self):
        url = build_salesforce_record_url("https://myorg.salesforce.com", "001xx000003DGb2")
        assert url == "https://myorg.salesforce.com/001xx000003DGb2"

    def test_empty_instance_url_raises(self):
        with pytest.raises(ValueError, match="required"):
            build_salesforce_record_url("", "001xx000003DGb2AAG")

    def test_none_instance_url_raises(self):
        with pytest.raises(ValueError, match="required"):
            build_salesforce_record_url(None, "001xx000003DGb2AAG")

    def test_empty_record_id_raises(self):
        with pytest.raises(ValueError, match="required"):
            build_salesforce_record_url("https://myorg.salesforce.com", "")

    def test_none_record_id_raises(self):
        with pytest.raises(ValueError, match="required"):
            build_salesforce_record_url("https://myorg.salesforce.com", None)

    def test_invalid_id_too_short(self):
        with pytest.raises(ValueError, match="must be 15 or 18"):
            build_salesforce_record_url("https://myorg.salesforce.com", "001xx")

    def test_invalid_id_too_long(self):
        with pytest.raises(ValueError, match="must be 15 or 18"):
            build_salesforce_record_url("https://myorg.salesforce.com", "001xx000003DGb2AAGXYZ")

    def test_multiple_trailing_slashes(self):
        url = build_salesforce_record_url("https://myorg.salesforce.com///", "001xx000003DGb2AAG")
        assert url == "https://myorg.salesforce.com/001xx000003DGb2AAG"

    def test_whitespace_in_record_id_stripped(self):
        url = build_salesforce_record_url("https://myorg.salesforce.com", " 001xx000003DGb2AAG ")
        assert url == "https://myorg.salesforce.com/001xx000003DGb2AAG"


# ── utc_now_naive ──


class TestUtcNowNaive:
    def test_returns_datetime(self):
        result = utc_now_naive()
        assert isinstance(result, datetime)

    def test_no_timezone_info(self):
        result = utc_now_naive()
        assert result.tzinfo is None

    def test_close_to_utc_now(self):
        before = datetime.now(timezone.utc).replace(tzinfo=None)
        result = utc_now_naive()
        after = datetime.now(timezone.utc).replace(tzinfo=None)
        assert before <= result <= after


# ── IconResolver ──


class TestIconResolver:
    def test_none_icon_returns_default(self):
        result = IconResolver.resolve_icon_url(None)
        assert result["type"] == "heroicon"
        assert result["icon"] == "beaker"
        assert result["url"] is None
        assert result["display"] == "beaker"

    def test_heroicon_default_type(self):
        result = IconResolver.resolve_icon_url("envelope")
        assert result["type"] == "heroicon"
        assert result["icon"] == "envelope"
        assert result["url"] is None
        assert result["display"] == "envelope"

    def test_heroicon_explicit_type(self):
        result = IconResolver.resolve_icon_url("envelope", icon_type="heroicon")
        assert result["type"] == "heroicon"
        assert result["url"] is None

    def test_custom_svg(self):
        result = IconResolver.resolve_icon_url("salesforce", icon_type="custom")
        assert result["type"] == "custom"
        assert result["icon"] == "salesforce"
        assert result["url"] == "/assets/icons/tools/salesforce.svg"
        assert result["display"] == "salesforce"

    def test_custom_svg_strips_extension(self):
        result = IconResolver.resolve_icon_url("salesforce.svg", icon_type="custom")
        assert result["icon"] == "salesforce"
        assert result["url"] == "/assets/icons/tools/salesforce.svg"

    def test_provider_icon_default_white(self):
        result = IconResolver.resolve_icon_url("openai", icon_type="provider")
        assert result["type"] == "provider"
        assert result["url"] == "/assets/icons/providers/openai_white.svg"
        assert result["variant"] == "white"

    def test_provider_icon_black_variant(self):
        result = IconResolver.resolve_icon_url("openai", icon_type="provider", variant="black")
        assert result["url"] == "/assets/icons/providers/openai_black.svg"
        assert result["variant"] == "black"

    def test_provider_icon_strips_extension(self):
        result = IconResolver.resolve_icon_url("openai.svg", icon_type="provider")
        assert result["icon"] == "openai"
        assert result["url"] == "/assets/icons/providers/openai_white.svg"

    def test_emoji_type(self):
        result = IconResolver.resolve_icon_url("\U0001f4da", icon_type="emoji")
        assert result["type"] == "emoji"
        assert result["icon"] == "\U0001f4da"
        assert result["url"] is None
        assert result["display"] == "\U0001f4da"

    def test_url_type(self):
        url = "https://example.com/icon.png"
        result = IconResolver.resolve_icon_url(url, icon_type="url")
        assert result["type"] == "url"
        assert result["url"] == url
        assert result["display"] == url

    def test_unknown_type_falls_back_to_heroicon(self):
        result = IconResolver.resolve_icon_url("some-icon", icon_type="nonexistent")
        assert result["type"] == "heroicon"
        assert result["url"] is None

    def test_get_icon_metadata_includes_color_and_animation(self):
        meta = IconResolver.get_icon_metadata(
            "envelope",
            icon_type="heroicon",
            icon_color="blue",
            animation_type="pulse_subtle",
        )
        assert meta["type"] == "heroicon"
        assert meta["color"] == "blue"
        assert meta["animation"] == "pulse_subtle"

    def test_get_icon_metadata_none_icon(self):
        meta = IconResolver.get_icon_metadata(None)
        assert meta["icon"] == "beaker"
        assert meta["color"] is None
        assert meta["animation"] is None
