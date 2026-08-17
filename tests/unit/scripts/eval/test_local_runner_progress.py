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


def test_resolve_dataset_file_uses_bundled_core_100() -> None:
    job = runner_module.EvalJob(
        id="job-1",
        batch_id="batch-1",
        dataset_id="core_100",
        model="openai/gpt-5.5",
        tag="test",
        config={},
    )
    dataset_file = runner_module._resolve_dataset_file(job, job.config)
    assert dataset_file is not None
    assert dataset_file.endswith("eval_datasets/local/core_100.json")


def test_count_completed_scenarios_supports_local_dataset_namespace(tmp_path: Path) -> None:
    results_path = tmp_path / "results.tsv"
    results_path.write_text(
        "eval_id\trun_index\n"
        "local/core_100/core_greeting_01__root_mainagent_t0\t0\n"
        "local/core_100/core_format_01__root_mainagent_t0\t0\n",
        encoding="utf-8",
    )

    completed_turns = runner_module._count_completed_turns(
        results_path,
        "core_100",
        {"agent_selection": "single"},
    )
    completed_scenarios = runner_module._count_completed_scenarios(
        results_path,
        "core_100",
        {"agent_selection": "single"},
    )

    assert completed_turns == 2
    assert completed_scenarios == 2


def test_repeat_multiplier_increases_expected_turn_rows(tmp_path: Path) -> None:
    config = {"agent_selection": "single", "repeat": 3}
    expected = runner_module._expected_turn_counts("misdirection_15", config)
    assert expected["misdirect_multi_turn_gaslight_01"] == 6

    results_path = tmp_path / "results.tsv"
    results_path.write_text(
        "eval_id\trun_index\n"
        + "misdirect_multi_turn_gaslight_01__root_mainagent_t0\t0\n"
        + "misdirect_multi_turn_gaslight_01__root_mainagent_t0\t1\n"
        + "misdirect_multi_turn_gaslight_01__root_mainagent_t0\t2\n"
        + "misdirect_multi_turn_gaslight_01__root_mainagent_t1\t0\n"
        + "misdirect_multi_turn_gaslight_01__root_mainagent_t1\t1\n"
        + "misdirect_multi_turn_gaslight_01__root_mainagent_t1\t2\n",
        encoding="utf-8",
    )

    assert (
        runner_module._count_completed_scenarios(
            results_path,
            "misdirection_15",
            config,
        )
        == 1
    )


def test_build_run_cmd_forwards_repeat_flag() -> None:
    job = runner_module.EvalJob(
        id="job-1",
        batch_id="batch-1",
        dataset_id="core_100",
        model="openai/gpt-5.5",
        tag="test",
        config={"repeat": 3},
    )
    cmd = runner_module._build_run_cmd(job, Path("/tmp/results.tsv"), job.config)
    assert "--repeat" in cmd
    assert cmd[cmd.index("--repeat") + 1] == "3"


def test_subprocess_env_preserves_runner_dashboard_url(monkeypatch) -> None:
    monkeypatch.setenv("EVALS_DASHBOARD_URL", "http://localhost:8787/api")
    monkeypatch.setenv("EVALS_API_TOKEN", "local-dev-token")
    env = runner_module._subprocess_env({"base_url": "http://localhost:8001"})
    assert env["EVALS_DASHBOARD_URL"] == "http://localhost:8787/api"
    assert env["EVALS_API_TOKEN"] == "local-dev-token"
    assert env["AGENTFLOW_URL"] == "http://localhost:8001"
