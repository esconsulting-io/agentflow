from __future__ import annotations

import pytest

from scripts.eval import judge as judge_module

pytestmark = pytest.mark.unit


def test_split_reference_calls_uses_explicit_lists_when_present():
    sub_agents, direct_tools = judge_module._split_reference_calls(
        reference_tool_calls=["RecordsAgent", "search_records"],
        reference_sub_agent_calls=["RecordsAgent"],
        reference_direct_tool_calls=["search_records"],
    )

    assert sub_agents == ["RecordsAgent"]
    assert direct_tools == ["search_records"]


def test_split_reference_calls_infers_agent_vs_tool_from_combined_calls():
    sub_agents, direct_tools = judge_module._split_reference_calls(
        reference_tool_calls=["RecordsAgent", "search_records", "TasksAgent", "list_tasks"],
        reference_sub_agent_calls=[],
        reference_direct_tool_calls=[],
    )

    assert sub_agents == ["RecordsAgent", "TasksAgent"]
    assert direct_tools == ["search_records", "list_tasks"]


def test_parse_logged_calls_handles_none_sentinel():
    parsed = judge_module._parse_logged_calls({"task_calls": "none"}, "task_calls")
    assert parsed == []


def test_compute_tool_f1_is_perfect_for_equal_sets():
    score = judge_module._compute_tool_f1(
        ["RecordsAgent", "search_records", "agent.reflect"],
        ["search_records", "agent.reflect", "RecordsAgent"],
    )
    assert score == pytest.approx(1.0)
