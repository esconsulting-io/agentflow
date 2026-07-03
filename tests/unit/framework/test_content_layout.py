"""Tests for the shared content-layout helpers."""

from __future__ import annotations

import pytest

from framework.content_layout import split_order_prefix, validate_agent_names


class TestSplitOrderPrefix:
    def test_no_prefix_returns_name_and_none(self):
        assert split_order_prefix("soul") == ("soul", None)

    def test_numeric_prefix_returns_name_and_order(self):
        assert split_order_prefix("10-soul") == ("soul", 10)

    def test_multi_digit_prefix(self):
        assert split_order_prefix("999-final") == ("final", 999)

    def test_name_with_hyphens_preserved(self):
        assert split_order_prefix("20-answer-format") == ("answer-format", 20)

    def test_name_starting_with_digits_but_no_dash_is_unchanged(self):
        # ``10soul`` is not a prefix — prefix requires a hyphen separator.
        assert split_order_prefix("10soul") == ("10soul", None)


class TestValidateAgentNames:
    def test_none_returns_empty_list(self):
        assert validate_agent_names(None) == []

    def test_empty_string_rejected(self):
        with pytest.raises(ValueError, match="cannot be blank"):
            validate_agent_names("", allow_single=True)

    def test_single_string_requires_opt_in(self):
        with pytest.raises(TypeError, match="must be list"):
            validate_agent_names("MainAgent")

    def test_single_string_returns_single_element_list_when_allowed(self):
        assert validate_agent_names("MainAgent", allow_single=True) == ["MainAgent"]

    def test_whitespace_single_string_rejected(self):
        with pytest.raises(ValueError, match="cannot contain leading or trailing whitespace"):
            validate_agent_names("  MainAgent  ", allow_single=True)

    def test_list_is_returned_as_list(self):
        assert validate_agent_names(["MainAgent", "RecordsAgent"]) == ["MainAgent", "RecordsAgent"]

    def test_duplicates_are_rejected(self):
        with pytest.raises(ValueError, match="duplicate agent name 'MainAgent'"):
            validate_agent_names(["MainAgent", "MainAgent", "RecordsAgent"])

    def test_whitespace_list_elements_rejected(self):
        with pytest.raises(ValueError, match="agents\\[0\\] cannot contain leading or trailing whitespace"):
            validate_agent_names([" MainAgent ", "RecordsAgent"])

    def test_empty_strings_rejected(self):
        with pytest.raises(ValueError, match="agents\\[1\\] cannot be blank"):
            validate_agent_names(["MainAgent", "", "RecordsAgent"])

    def test_non_string_list_elements_raise(self):
        with pytest.raises(TypeError, match="agents list entries must be strings; item 1 has type int"):
            validate_agent_names(["MainAgent", 42, None, "RecordsAgent"])

    def test_invalid_type_raises(self):
        with pytest.raises(TypeError, match="agents must be str | list"):
            validate_agent_names(42)

    def test_dict_raises(self):
        # YAML like ``agents: {key: value}`` decodes to a dict — reject it
        # instead of silently treating the keys as agent names.
        with pytest.raises(TypeError, match="agents must be str | list"):
            validate_agent_names({"MainAgent": True})
