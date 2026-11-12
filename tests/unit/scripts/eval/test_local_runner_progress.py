from __future__ import annotations

from pathlib import Path

from scripts.eval import local_runner as runner_module


def test_estimate_total_scenarios_counts_scenarios_not_turns() -> None:
    assert runner_module._estimate_total_scenarios("harness_scorecard", {"agent_selection": "single"}) == 8
    assert runner_module._estimate_total_turns("harness_scorecard", {"agent_selection": "single"}) == 9


def test_expected_turn_counts_includes_multi_turn_scenarios() -> None:
    counts = runner_module._expected_turn_counts(
        "harness_scorecard",
        {"agent_selection": "single"},
    )
    assert len(counts) == 8
    assert counts["harness_multiturn_continuity_01"] == 2
    assert runner_module._estimate_total_turns("harness_scorecard", {"agent_selection": "single"}) == 9


def test_count_completed_turns_ignores_malformed_tsv_lines(tmp_path: Path) -> None:
    results_path = tmp_path / "results.tsv"
    results_path.write_text(
        "eval_id\trun_index\n"
        "harness_wiki_read_01__root_mainagent_t0\t0\n"
        '{"records" - dashboard_tag\t0\n'
        "harness_multiturn_continuity_01__root_mainagent_t0\t0\n"
        "harness_multiturn_continuity_01__root_mainagent_t1\t0\n",
        encoding="utf-8",
    )

    completed_turns = runner_module._count_completed_turns(
        results_path,
        "harness_scorecard",
        {"agent_selection": "single"},
    )
    completed_scenarios = runner_module._count_completed_scenarios(
        results_path,
        "harness_scorecard",
        {"agent_selection": "single"},
    )

    assert completed_turns == 3
    assert completed_scenarios == 2


def test_count_completed_scenarios_waits_for_all_turns(tmp_path: Path) -> None:
    results_path = tmp_path / "results.tsv"
    results_path.write_text(
        "eval_id\trun_index\nharness_multiturn_continuity_01__root_mainagent_t0\t0\n",
        encoding="utf-8",
    )

    assert (
        runner_module._count_completed_scenarios(
            results_path,
            "harness_scorecard",
            {"agent_selection": "single"},
        )
        == 0
    )


def test_resolve_dataset_file_uses_bundled_demo_smoke() -> None:
    job = runner_module.EvalJob(
        id="job-1",
        batch_id="batch-1",
        dataset_id="demo_smoke",
        model="openai/gpt-5.5",
        tag="test",
        config={},
    )
    dataset_file = runner_module._resolve_dataset_file(job, job.config)
    assert dataset_file is not None
    assert dataset_file.endswith("eval_datasets/local/demo_smoke.json")


def test_count_completed_scenarios_supports_local_dataset_namespace(tmp_path: Path) -> None:
    results_path = tmp_path / "results.tsv"
    results_path.write_text(
        "eval_id\trun_index\n"
        "local/harness_scorecard/harness_question_clarification_01__root_mainagent_t0\t0\n"
        "local/harness_scorecard/harness_writing_format_01__root_mainagent_t0\t0\n",
        encoding="utf-8",
    )

    completed_turns = runner_module._count_completed_turns(
        results_path,
        "harness_scorecard",
        {"agent_selection": "single"},
    )
    completed_scenarios = runner_module._count_completed_scenarios(
        results_path,
        "harness_scorecard",
        {"agent_selection": "single"},
    )

    assert completed_turns == 2
    assert completed_scenarios == 2


def test_repeat_multiplier_increases_expected_turn_rows(tmp_path: Path) -> None:
    config = {"agent_selection": "single", "repeat": 3}
    expected = runner_module._expected_turn_counts("harness_scorecard", config)
    assert expected["harness_multiturn_continuity_01"] == 6

    results_path = tmp_path / "results.tsv"
    results_path.write_text(
        "eval_id\trun_index\n"
        + "harness_multiturn_continuity_01__root_mainagent_t0\t0\n"
        + "harness_multiturn_continuity_01__root_mainagent_t0\t1\n"
        + "harness_multiturn_continuity_01__root_mainagent_t0\t2\n"
        + "harness_multiturn_continuity_01__root_mainagent_t1\t0\n"
        + "harness_multiturn_continuity_01__root_mainagent_t1\t1\n"
        + "harness_multiturn_continuity_01__root_mainagent_t1\t2\n",
        encoding="utf-8",
    )

    assert (
        runner_module._count_completed_scenarios(
            results_path,
            "harness_scorecard",
            config,
        )
        == 1
    )


def test_build_run_cmd_forwards_repeat_flag() -> None:
    job = runner_module.EvalJob(
        id="job-1",
        batch_id="batch-1",
        dataset_id="core",
        model="openai/gpt-5.5",
        tag="test",
        config={"repeat": 3},
    )
    cmd = runner_module._build_run_cmd(job, Path("/tmp/results.tsv"), job.config)
    assert "--repeat" in cmd
    assert cmd[cmd.index("--repeat") + 1] == "3"


def test_forced_base_url_overrides_localhost_job_config(monkeypatch) -> None:
    monkeypatch.setenv("EVAL_RUNNER_FORCE_BASE_URL", "https://agent.example.com/")
    job = runner_module.EvalJob(
        id="job-1",
        batch_id="batch-1",
        dataset_id="core",
        model="openai/gpt-5.5",
        tag="test",
        config={"base_url": "http://localhost:8001", "auth_mode": "none", "repeat": 1},
    )
    effective = runner_module._effective_job_config(job.config)
    assert effective["base_url"] == "https://agent.example.com"
    assert effective["auth_mode"] == "m2m"
    cmd = runner_module._build_run_cmd(job, Path("/tmp/results.tsv"), effective)
    assert cmd[cmd.index("--base-url") + 1] == "https://agent.example.com"
    assert cmd[cmd.index("--auth-mode") + 1] == "m2m"


def test_resolve_base_url_prefers_job_config_without_force(monkeypatch) -> None:
    monkeypatch.delenv("EVAL_RUNNER_FORCE_BASE_URL", raising=False)
    monkeypatch.setenv("EVAL_BASE_URL", "https://agent.from-env.example.com")
    assert runner_module._resolve_base_url({"base_url": "http://localhost:8001"}) == "http://localhost:8001"


def test_build_run_cmd_forwards_encoded_model_target() -> None:
    job = runner_module.EvalJob(
        id="job-1",
        batch_id="batch-1",
        dataset_id="core",
        model="openai/gpt-5.4@high",
        tag="test",
        config={},
    )
    cmd = runner_module._build_run_cmd(job, Path("/tmp/results.tsv"), job.config)
    assert cmd[cmd.index("--model") + 1] == "openai/gpt-5.4@high"


def test_subprocess_env_preserves_runner_dashboard_url(monkeypatch) -> None:
    monkeypatch.setenv("EVALS_DASHBOARD_URL", "http://localhost:8787/api")
    monkeypatch.setenv("EVALS_API_TOKEN", "local-dev-token")
    env = runner_module._subprocess_env({"base_url": "http://localhost:8001"})
    assert env["EVALS_DASHBOARD_URL"] == "http://localhost:8787/api"
    assert env["EVALS_API_TOKEN"] == "local-dev-token"
    assert env["AGENTFLOW_URL"] == "http://localhost:8001"


def test_judge_models_reads_list_and_falls_back_to_default() -> None:
    assert runner_module._judge_models(
        {"judge_models": ["openai/gpt-5.4", "anthropic/claude-sonnet-4-6", "openai/gpt-5.4"]}
    ) == ["openai/gpt-5.4", "anthropic/claude-sonnet-4-6"]
    assert runner_module._judge_models({"judge_model": "openai/gpt-5.4-mini"}) == ["openai/gpt-5.4-mini"]
    assert runner_module._judge_models({}) == [runner_module.DEFAULT_JUDGE_MODEL]


def test_job_replay_id_is_the_job_that_ran_the_agent() -> None:
    job = runner_module.EvalJob(
        id="job-1",
        batch_id="batch-1",
        dataset_id="core",
        model="openai/gpt-5.5",
        tag="test",
        config={"replay_id": "should-not-override-the-actual-replay"},
    )
    assert runner_module._job_replay_id(job) == "job-1"


def test_judge_run_tag_is_unique_per_judge_when_a_job_has_several() -> None:
    tag = "dashboard_abc_core_gpt_5_5"
    assert runner_module._judge_run_tag(tag, "openai/gpt-5.4", judge_count=1) == tag
    assert runner_module._judge_run_tag(tag, "openai/gpt-5.4", judge_count=2) == f"{tag}_openai_gpt_5_4"
    assert (
        runner_module._judge_run_tag(tag, "anthropic/claude-sonnet-4-6", judge_count=2)
        == f"{tag}_anthropic_claude_sonnet_4_6"
    )
    assert runner_module._judge_run_tag(tag, "openai/gpt-5.4", judge_count=2) != runner_module._judge_run_tag(
        tag, "anthropic/claude-sonnet-4-6", judge_count=2
    )


def test_build_judge_cmd_passes_explicit_judge_model() -> None:
    job = runner_module.EvalJob(
        id="job-1",
        batch_id="batch-1",
        dataset_id="core",
        model="openai/gpt-5.5",
        tag="test",
        config={"judge_model": "openai/gpt-5.4"},
    )
    cmd = runner_module._build_judge_cmd(
        job,
        Path("/tmp/results.tsv"),
        Path("/tmp/scored.tsv"),
        job.config,
        judge_model="anthropic/claude-sonnet-4-6",
    )
    assert cmd[cmd.index("--judge-model") + 1] == "anthropic/claude-sonnet-4-6"


def test_build_upload_cmd_includes_judge_replay_and_optional_traces(tmp_path: Path) -> None:
    scored_path = tmp_path / "scored.tsv"
    scored_path.write_text("eval_id\n", encoding="utf-8")
    (tmp_path / "results.traces.jsonl").write_text("{}\n", encoding="utf-8")
    job = runner_module.EvalJob(
        id="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        batch_id="batch-1",
        dataset_id="core",
        model="openai/gpt-5.5",
        tag="dashboard_tag",
        config={},
    )
    with_traces = runner_module._build_upload_cmd(
        job,
        scored_path,
        {},
        "abc123",
        "http://localhost:8787/api",
        tag="dashboard_tag_gpt_5_4",
        judge_model="openai/gpt-5.4",
        replay_id=job.id,
        include_traces=True,
    )
    assert with_traces[with_traces.index("--tag") + 1] == "dashboard_tag_gpt_5_4"
    assert with_traces[with_traces.index("--judge-model") + 1] == "openai/gpt-5.4"
    assert with_traces[with_traces.index("--replay-id") + 1] == job.id
    assert "--trace-jsonl" in with_traces

    without_traces = runner_module._build_upload_cmd(
        job,
        scored_path,
        {},
        "abc123",
        "http://localhost:8787/api",
        judge_model="anthropic/claude-sonnet-4-6",
        replay_id=job.id,
        include_traces=False,
    )
    assert "--trace-jsonl" not in without_traces
