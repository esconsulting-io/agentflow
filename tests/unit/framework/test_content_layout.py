"""Tests for the shared content-layout helpers."""

from __future__ import annotations

import pytest

from framework.content_layout import normalize_agents, split_order_prefix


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


class TestNormalizeAgents:
    def test_none_returns_empty_list(self):
        assert normalize_agents(None) == []

    def test_empty_string_returns_empty_list(self):
        assert normalize_agents("") == []

    def test_single_string_returns_single_element_list(self):
        assert normalize_agents("MainAgent") == ["MainAgent"]

    def test_whitespace_stripped_from_single_string(self):
        assert normalize_agents("  MainAgent  ") == ["MainAgent"]

    def test_list_is_returned_as_list(self):
        assert normalize_agents(["MainAgent", "RecordsAgent"]) == ["MainAgent", "RecordsAgent"]

    def test_duplicates_are_removed_preserving_first_occurrence(self):
        assert normalize_agents(["MainAgent", "MainAgent", "RecordsAgent", "MainAgent"]) == [
            "MainAgent",
            "RecordsAgent",
        ]

    def test_whitespace_stripped_from_list_elements(self):
        assert normalize_agents([" MainAgent ", "RecordsAgent"]) == ["MainAgent", "RecordsAgent"]

    def test_empty_strings_dropped_from_list(self):
        assert normalize_agents(["MainAgent", "", "  ", "RecordsAgent"]) == ["MainAgent", "RecordsAgent"]

    def test_non_string_list_elements_raise(self):
        with pytest.raises(TypeError, match="agent list entries must be strings; item 1 has type int"):
            normalize_agents(["MainAgent", 42, None, "RecordsAgent"])

    def test_invalid_type_raises(self):
        with pytest.raises(TypeError, match="agent must be str | list"):
            normalize_agents(42)

    def test_dict_raises(self):
        # YAML like ``agents: {key: value}`` decodes to a dict — reject it
        # instead of silently treating the keys as agent names.
        with pytest.raises(TypeError, match="agent must be str | list"):
            normalize_agents({"MainAgent": True})
