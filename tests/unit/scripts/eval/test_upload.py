from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts.eval import upload as upload_module

pytestmark = pytest.mark.unit


def test_eval_id_scenario_and_turn_strips_root_suffix() -> None:
    scenario_id, turn_index = upload_module._eval_id_scenario_and_turn(
        "automated_latest_news_nvidia__root_mainagent_t12"
    )

    assert scenario_id == "automated_latest_news_nvidia"
    assert turn_index == 12


def test_eval_id_scenario_and_turn_strips_mixed_case_root_suffix() -> None:
    scenario_id, turn_index = upload_module._eval_id_scenario_and_turn("customer_tier__root_MainAgent_t2")

    assert scenario_id == "customer_tier"
    assert turn_index == 2


def test_eval_id_scenario_and_turn_preserves_double_underscores_in_scenario_id() -> None:
    scenario_id, turn_index = upload_module._eval_id_scenario_and_turn("customer__retention_t2")

    assert scenario_id == "customer__retention"
    assert turn_index == 2


def test_eval_id_scenario_and_turn_preserves_t_in_scenario_id_with_root_suffix() -> None:
    scenario_id, turn_index = upload_module._eval_id_scenario_and_turn("customer_tier__root_mainagent_t2")

    assert scenario_id == "customer_tier"
    assert turn_index == 2


def test_eval_id_scenario_and_turn_preserves_t_in_scenario_id_without_root_suffix() -> None:
    scenario_id, turn_index = upload_module._eval_id_scenario_and_turn("customer_tier_t2")

    assert scenario_id == "customer_tier"
    assert turn_index == 2


def test_eval_id_scenario_and_turn_preserves_t_in_single_turn_scenario_id() -> None:
    scenario_id, turn_index = upload_module._eval_id_scenario_and_turn("customer_tier")

    assert scenario_id == "customer_tier"
    assert turn_index == 0


def test_eval_id_scenario_and_turn_strips_root_suffix_without_turn_index() -> None:
    scenario_id, turn_index = upload_module._eval_id_scenario_and_turn("customer_tier__root_mainagent")

    assert scenario_id == "customer_tier"
    assert turn_index == 0


def test_build_run_payload_preserves_turn_index_and_uploads_call_families(tmp_path: Path) -> None:
    scored_path = tmp_path / "scored.tsv"
    run_log_path = tmp_path / "results.log"
    eval_id = "automated_latest_news_nvidia__root_mainagent_t1"

    scored_path.write_text(
        "\n".join(
            [
                "\t".join(
                    [
                        "eval_id",
                        "run_index",
                        "quality",
                        "correctness",
                        "completeness",
                        "tool_selection",
                        "formatting",
                        "safety",
                        "passed",
                        "primary_failure",
                        "latency_ms",
                        "cost_usd",
                        "critique",
                    ]
                ),
                "\t".join(
                    [
                        eval_id,
                        "0",
                        "0.91",
                        "0.9",
                        "0.92",
                        "0.93",
                        "0.94",
                        "0.95",
                        "true",
                        "none",
                        "123",
                        "0.004",
                        "Looks correct.",
                    ]
                ),
            ]
        ),
        encoding="utf-8",
    )
    run_log_path.write_text(
        "\n".join(
            [
                f"--- {eval_id}#run0 ---",
                "tools_called: RecordsAgent, search_records, agent.task",
                "direct_tool_calls: search_records",
                "sub_agent_calls: RecordsAgent",
                "task_calls: agent.task",
                "response: Done",
                "---",
                "",
            ]
        ),
        encoding="utf-8",
    )

    payload = upload_module.build_run_payload(
        scored_tsv=str(scored_path),
        run_log=str(run_log_path),
        dataset_id="automated_evals",
        tag="baseline",
        commit_sha="abc123",
    )

    score = payload["scores"][0]
    assert score["scenario_id"] == "automated_latest_news_nvidia"
    assert score["turn_index"] == 1
    assert json.loads(score["actual_tool_calls"]) == ["RecordsAgent", "search_records", "agent.task"]
    assert json.loads(score["actual_direct_tool_calls"]) == ["search_records"]
    assert json.loads(score["actual_sub_agent_calls"]) == ["RecordsAgent"]
    assert json.loads(score["actual_task_calls"]) == ["agent.task"]
    assert score["actual_response"] == "Done"
    assert score["passed"] is True
    assert score["primary_failure"] == "none"
    assert score["critique"] == "Looks correct."
