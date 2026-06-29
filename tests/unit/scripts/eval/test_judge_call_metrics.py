from __future__ import annotations

import pytest

from scripts.eval import judge as judge_module

pytestmark = pytest.mark.unit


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
