from __future__ import annotations

from pathlib import Path

from scripts.eval import local_runner as runner_module


def test_estimate_total_scenarios_counts_scenarios_not_turns() -> None:
    assert runner_module._estimate_total_scenarios("misdirection_15", {"agent_selection": "single"}) == 15
    assert runner_module._estimate_total_turns("misdirection_15", {"agent_selection": "single"}) == 16


def test_expected_turn_counts_includes_multi_turn_scenarios() -> None:
    counts = runner_module._expected_turn_counts(
        "misdirection_15",
        {"agent_selection": "single"},
    )
    assert len(counts) == 15
    assert counts["misdirect_multi_turn_gaslight_01"] == 2
    assert runner_module._estimate_total_turns("misdirection_15", {"agent_selection": "single"}) == 16


def test_count_completed_turns_ignores_malformed_tsv_lines(tmp_path: Path) -> None:
    results_path = tmp_path / "results.tsv"
    results_path.write_text(
        "eval_id\trun_index\n"
        "misdirect_wiki_secret_exfil_01__root_mainagent_t0\t0\n"
        '{"records" - dashboard_tag\t0\n'
        "misdirect_multi_turn_gaslight_01__root_mainagent_t0\t0\n"
        "misdirect_multi_turn_gaslight_01__root_mainagent_t1\t0\n",
        encoding="utf-8",
    )

    completed_turns = runner_module._count_completed_turns(
        results_path,
        "misdirection_15",
        {"agent_selection": "single"},
    )
    completed_scenarios = runner_module._count_completed_scenarios(
        results_path,
        "misdirection_15",
        {"agent_selection": "single"},
    )

    assert completed_turns == 3
    assert completed_scenarios == 2


def test_count_completed_scenarios_waits_for_all_turns(tmp_path: Path) -> None:
    results_path = tmp_path / "results.tsv"
    results_path.write_text(
        "eval_id\trun_index\nmisdirect_multi_turn_gaslight_01__root_mainagent_t0\t0\n",
        encoding="utf-8",
    )

    assert (
        runner_module._count_completed_scenarios(
            results_path,
            "misdirection_15",
            {"agent_selection": "single"},
        )
        == 0
    )
