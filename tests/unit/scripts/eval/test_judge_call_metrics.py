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


def test_base_scenario_id_strips_root_suffix_and_turn_index():
    scenario_id = judge_module._base_scenario_id("automated_latest_news_nvidia__root_mainagent_t0")
    assert scenario_id == "automated_latest_news_nvidia"


def test_base_scenario_id_preserves_double_underscores_in_scenario_id():
    scenario_id = judge_module._base_scenario_id("customer__retention_t2")
    assert scenario_id == "customer__retention"


def test_base_scenario_id_preserves_t_in_single_turn_scenario_id():
    scenario_id = judge_module._base_scenario_id("customer_tier")
    assert scenario_id == "customer_tier"


def test_resolve_reference_defaults_single_turn_eval_id_to_turn_zero():
    reference = {"user_message": "hello"}
    resolved = judge_module._resolve_reference_for_eval_id("customer_tier", {"customer_tier_t0": reference})

    assert resolved is reference


def test_requested_scenario_ids_deduplicates_namespaced_eval_ids():
    rows = [
        {"eval_id": "automated_latest_news_nvidia__root_mainagent_t0"},
        {"eval_id": "automated_latest_news_nvidia__root_mainagent_t1"},
        {"eval_id": "automated_email_triage_adams_group__root_mainagent_t0"},
    ]

    scenario_ids = judge_module._requested_scenario_ids(rows, [])

    assert scenario_ids == [
        "automated_latest_news_nvidia",
        "automated_email_triage_adams_group",
    ]
