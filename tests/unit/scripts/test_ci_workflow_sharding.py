from pathlib import Path

import yaml


def _workflow() -> dict:
    return yaml.safe_load(Path(".github/workflows/ci.yml").read_text(encoding="utf-8"))


def test_ci_workflow_keeps_service_backed_tests_serial_and_stable_blocking_check() -> None:
    jobs = _workflow()["jobs"]
    unit_job = jobs["test-unit"]
    serial_job = jobs["test-serial"]
    blocking_job = jobs["test"]

    assert unit_job["strategy"]["fail-fast"] is False
    assert unit_job["strategy"]["matrix"]["include"] == [
        {"shard_number": 1, "shard_index": 0},
        {"shard_number": 2, "shard_index": 1},
    ]
    assert "services" not in unit_job
    assert set(serial_job["services"]) == {"postgres", "redis"}
    serial_steps = {step.get("name"): step for step in serial_job["steps"]}
    assert serial_steps.keys() >= {
        "Setup Deno",
        "Export Deno runtime path",
        "Provision disposable CI tenant",
        "Check application import",
        "Run serial database and security shard",
    }
    serial_test_env = serial_steps["Run serial database and security shard"]["env"]
    assert serial_test_env["TENANT"] == "syncly"
    assert serial_test_env["ALLOW_USAGE_LATENCY_STAGES_TESTS_ON_SYNCLY"] == "1"
    assert serial_test_env["ALLOW_USAGE_SUMMARY_TESTS_ON_SYNCLY"] == "1"
    assert "AGENTFLOW_DENO_PATH=$(command -v deno)" in serial_steps["Export Deno runtime path"]["run"]
    assert blocking_job["name"] == "test"
    assert set(blocking_job["needs"]) == {"test-unit", "test-serial"}
    assert blocking_job["if"] == "always()"


def test_ci_runner_includes_components_excludes_optional_probes_and_fails_selected_skips() -> None:
    runner = Path("scripts/run_ci_tests.sh").read_text(encoding="utf-8")
    test_config = yaml.safe_load(Path("tests/config/test_runner_config.yaml").read_text(encoding="utf-8"))

    assert "not live and not performance" in runner
    assert "not component" not in runner
    assert "ci_component" not in runner
    assert "-p scripts.ci_test_sharding" in runner
    assert 'CI_FAIL_ON_SKIP="${CI_FAIL_ON_SKIP:-1}"' in runner
    assert 'CI_UNIT_SHARD_TOTAL="${CI_UNIT_SHARD_TOTAL:-2}"' in runner
    assert "component" not in test_config["profiles"]["ci"]["exclude_markers"]
    assert "performance" in test_config["profiles"]["ci"]["exclude_markers"]
    assert "parallel_workers" not in test_config["profiles"]["ci"]
