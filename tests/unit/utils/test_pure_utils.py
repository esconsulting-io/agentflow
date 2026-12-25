"""Tests for pure-logic utility modules."""

from datetime import datetime, timezone
import json

from agentflow_core.utils.datetime_utils import utc_now_naive
from agentflow_core.utils.icon_resolver import get_icon_metadata
from agentflow_core.utils.serialization import cleanup_json_response, safe_json_loads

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

    def test_invalid_json_returns_input_unchanged(self):
        for raw in ("not json at all", '{"a": 1', ""):
            assert safe_json_loads(raw) == raw, f"unparseable input changed: {raw!r}"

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
    def test_get_icon_metadata_returns_icon_key(self):
        assert get_icon_metadata("envelope") == {"icon": "envelope", "url": None, "display": "envelope"}

    def test_get_icon_metadata_none_icon(self):
        assert get_icon_metadata(None) == {"icon": "beaker", "url": None, "display": "beaker"}
