"""Tests for pure-logic utility modules."""

from datetime import datetime, timezone
import json

from framework.utils.datetime_utils import utc_now_naive
from framework.utils.icon_resolver import get_icon_metadata, resolve_icon
from framework.utils.serialization import cleanup_json_response, safe_json_loads

# ── cleanup_json_response ──


class TestCleanupJsonResponse:
    def test_cleanup_cases(self):
        cases = [
            ('{"a": 1}', '{"a": 1}'),
            ('  {"a": 1}  ', '{"a": 1}'),
            ('```json\n{"key": "value"}\n```', '{"key": "value"}'),
            ('```\n{"key": "value"}\n```', '{"key": "value"}'),
            ("```JSON\n[1, 2, 3]\n```", "[1, 2, 3]"),
            ('{"outer": {"inner": [1, 2]}}', '{"outer": {"inner": [1, 2]}}'),
            ('```json\n  {"a": 1}  \n```', '{"a": 1}'),
            ("", ""),
            ("   \n  ", ""),
            ('`not fenced` {"a": 1}', '`not fenced` {"a": 1}'),
            ('```json\n{"a": 1}', '```json\n{"a": 1}'),
        ]

        for raw, expected in cases:
            assert cleanup_json_response(raw) == expected, f"cleanup failed for {raw!r}"

    def test_multiline_json_in_fence(self):
        raw = '```json\n{\n  "a": 1,\n  "b": 2\n}\n```'
        result = cleanup_json_response(raw)
        parsed = json.loads(result)
        assert parsed == {"a": 1, "b": 2}


# ── safe_json_loads ──


class TestSafeJsonLoads:
    def test_parses_valid_json_shapes(self):
        cases = [
            ('{"a": 1}', {"a": 1}),
            ("[1, 2, 3]", [1, 2, 3]),
            ('"hello"', "hello"),
            ("42", 42),
            ('```json\n{"key": "value"}\n```', {"key": "value"}),
            ('  {"a": 1}  ', {"a": 1}),
        ]

        for raw, expected in cases:
            assert safe_json_loads(raw) == expected, f"JSON parsing failed for {raw!r}"

    def test_invalid_json_uses_original_or_explicit_fallback(self):
        cases = [
            ("not json at all", None, "not json at all"),
            ('{"a": 1', None, '{"a": 1'),
            ("bad", {"default": True}, {"default": True}),
            ("", "fb", "fb"),
            ("", None, ""),
        ]

        for raw, fallback, expected in cases:
            result = safe_json_loads(raw) if fallback is None else safe_json_loads(raw, fallback=fallback)
            assert result == expected, f"fallback handling failed for {raw!r}"

    def test_non_string_inputs_are_returned_unchanged(self):
        values = [42, None, [1, 2], {"k": "v"}]
        for value in values:
            assert safe_json_loads(value) == value, f"non-string input changed: {value!r}"

    def test_context_does_not_affect_result(self):
        cases = [('{"a": 1}', {"a": 1}), ("bad", "bad")]
        for raw, expected in cases:
            assert safe_json_loads(raw, context="test_ctx") == expected

    def test_nested_json_parsed(self):
        raw = '{"outer": {"inner": [1, 2, 3]}}'
        result = safe_json_loads(raw)
        assert result["outer"]["inner"] == [1, 2, 3]


# ── utc_now_naive ──


class TestUtcNowNaive:
    def test_returns_current_naive_utc_datetime(self):
        before = datetime.now(timezone.utc).replace(tzinfo=None)
        result = utc_now_naive()
        after = datetime.now(timezone.utc).replace(tzinfo=None)
        assert isinstance(result, datetime)
        assert result.tzinfo is None
        assert before <= result <= after


# ── icon_resolver ──


class TestIconResolver:
    def test_resolves_supported_icon_types(self):
        cases = [
            (None, None, {}, {"type": "heroicon", "icon": "beaker", "url": None, "display": "beaker"}),
            ("envelope", None, {}, {"type": "heroicon", "icon": "envelope", "url": None, "display": "envelope"}),
            (
                "envelope",
                "heroicon",
                {},
                {"type": "heroicon", "icon": "envelope", "url": None, "display": "envelope"},
            ),
            (
                "salesforce",
                "custom",
                {},
                {"type": "custom", "icon": "salesforce", "url": None, "display": "salesforce"},
            ),
            ("openai", "provider", {}, {"type": "provider", "url": None, "variant": "white"}),
            ("openai", "provider", {"variant": "black"}, {"type": "provider", "url": None, "variant": "black"}),
            (
                "\U0001f4da",
                "emoji",
                {},
                {"type": "emoji", "icon": "\U0001f4da", "url": None, "display": "\U0001f4da"},
            ),
            (
                "https://example.com/icon.png",
                "url",
                {},
                {
                    "type": "url",
                    "url": "https://example.com/icon.png",
                    "display": "https://example.com/icon.png",
                },
            ),
        ]

        for icon, icon_type, kwargs, expected in cases:
            result = resolve_icon(icon, icon_type=icon_type, **kwargs)
            assert all(result[key] == value for key, value in expected.items()), (
                f"unexpected {icon_type or 'default'} icon metadata for {icon!r}: {result!r}"
            )

    def test_svg_extensions_are_removed_from_named_icons(self):
        cases = [("salesforce.svg", "custom", "salesforce"), ("openai.svg", "provider", "openai")]
        for icon, icon_type, expected in cases:
            result = resolve_icon(icon, icon_type=icon_type)
            assert result["icon"] == expected
            assert result["url"] is None

    def test_unknown_type_falls_back_to_heroicon(self):
        result = resolve_icon("some-icon", icon_type="nonexistent")
        assert result["type"] == "heroicon"
        assert result["url"] is None

    def test_get_icon_metadata_includes_color_and_animation(self):
        meta = get_icon_metadata(
            "envelope",
            icon_type="heroicon",
            icon_color="blue",
            animation_type="pulse_subtle",
        )
        assert meta["type"] == "heroicon"
        assert meta["color"] == "blue"
        assert meta["animation"] == "pulse_subtle"

    def test_get_icon_metadata_none_icon(self):
        meta = get_icon_metadata(None)
        assert meta["icon"] == "beaker"
        assert meta["color"] is None
        assert meta["animation"] is None
