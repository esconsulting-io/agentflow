"""What ``make test-changed`` runs when the affected tests take longer than its budget (``scripts/local_tests``)."""

from __future__ import annotations

import os
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace

import pytest

from scripts.local_tests import budget, progress, run
from scripts.local_tests.budget import Plan

SECONDS = {
    "edited.py::quick": 1.0,
    "edited.py::slow": 89.0,
    "a.py::near": 5.0,
    "a.py::cheap": 0.2,
    "b.py::middle": 2.0,
    "b.py::slow": 30.0,
}
PLAN = Plan(edited=["edited.py"], early=["a.py::near"])


def test_every_reason_gets_its_cheapest_tests_early() -> None:
    reasons = [["b.py::slow", "b.py::middle", "a.py::near", "a.py::cheap"], ["b.py::slow"]]
    assert budget.cheapest_per_reason(reasons, SECONDS) == {"a.py::cheap", "b.py::middle", "a.py::near", "b.py::slow"}
    assert budget.cheapest_per_reason(reasons[:1], SECONDS) == {"a.py::cheap", "b.py::middle", "a.py::near"}


@pytest.mark.parametrize(
    ("limit", "started"),
    [
        (1, ["edited.py::quick", "edited.py::slow"]),
        (91, ["edited.py::quick", "edited.py::slow", "a.py::near"]),
        (95.1, ["edited.py::quick", "edited.py::slow", "a.py::near", "a.py::cheap"]),
        (1000, list(SECONDS)),
    ],
)
def test_edited_files_then_early_tests_then_the_cheapest_start_within_the_limit(
    limit: float, started: list[str]
) -> None:
    assert budget.seconds_until(limit, PLAN, SECONDS) == set(started)


def test_each_worker_starts_with_urgent_tests_and_shared_fixtures_stay_together() -> None:
    seconds = {"plain.py::a": 8.0, "shared.py::a": 2.0, "edited.py::a": 3.0}
    seconds |= {"plain.py::b": 4.0, "shared.py::b": 5.0, "edited.py::b": 6.0}
    ordered = budget.in_turn(list(seconds), Plan(["edited.py"], ["plain.py::b"]), seconds, 2, {"shared.py"})
    assert [ordered[:3], ordered[3:]] == [
        ["edited.py::a", "plain.py::b", "plain.py::a"],
        ["edited.py::b", "shared.py::a", "shared.py::b"],
    ]


@pytest.mark.parametrize(("limit", "expected"), [(128.3, [127.2, 1.0]), (95.5, [95.2, 1.0])])
def test_only_a_selection_that_takes_too_long_is_cut(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, limit: float, expected: list[float]
) -> None:
    monkeypatch.setattr(progress, "recorded_seconds", lambda: (SECONDS, {"c.py::quick": 1.0}))
    tests = [*SECONDS, "c.py::quick"]
    choice = SimpleNamespace(tests=tests, reasons=[["a.py::near"]])
    tiers = [["edited.py", "a.py", "b.py"], ["c.py"]]
    total, by_tier = run.plan_budget(tiers, choice, ["edited.py", "product.py"], limit, tmp_path)
    assert (total, by_tier) == (pytest.approx(128.2), pytest.approx(expected))
    assert (tmp_path / budget.PLAN).exists() is (total > limit)


def run_with_budget(directory: Path, workers: int) -> tuple[run.Report, int]:
    """Run ``directory``'s tests as ``run.py`` does. A test creates the file that says the time is up."""
    Plan(edited=["test_edited.py"], early=["test_other.py::test_time_passes"]).save(directory)
    (directory / "deselect.json").write_text('["test_other.py::test_unaffected"]')
    session = run.Session("unit", [], workers, directory)
    # This test may itself run under make test-changed, with its settings and workers.
    inherited = {
        name: value for name, value in os.environ.items() if not name.startswith(("AGENTFLOW_TEST_", "PYTEST_"))
    }
    environment = inherited | {
        "PYTHONPATH": str(run.ROOT),
        "AGENTFLOW_TEST_BUDGET": str(directory),
        "AGENTFLOW_TEST_DESELECT": str(directory / "deselect.json"),
        "AGENTFLOW_TEST_DURATIONS": str(directory / "seconds.json"),
        "AGENTFLOW_TEST_EVENTS": str(session.events),
        "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
    }
    command = [sys.executable, "-m", "pytest", "-p", "scripts.local_tests.progress", "-p", "xdist"]
    command += ["-n", str(workers), "--dist=worksteal", "--max-worker-restart=0"] if workers > 1 else []
    with session.log.open("w") as log:
        done = subprocess.run(command, cwd=directory, env=environment, stdout=log, stderr=log, check=False, timeout=60)
    session.exit_code = done.returncode
    report = run.Report([session], started=0.0)
    for event in session.read():
        report.take(session, event)
    report.time_is_up = (directory / run.TIME_IS_UP).exists()
    return report, report.finish(asked=False)


OTHER = """
import pathlib, pytest
@pytest.fixture(scope="module")
def service():
    yield
def test_time_passes(service):
    pathlib.Path("time-is-up").touch()
def test_left_out(service):
    raise AssertionError
def test_unaffected():
    raise AssertionError
"""


@pytest.mark.parametrize(
    ("last", "result", "exit_code"),
    [
        ("pass", "none failed", 0),
        ("pytest.skip('not here')", "none failed", 0),
        ("raise AssertionError", "1 failed", 1),
    ],
)
def test_when_the_time_is_up_only_edited_files_run_on(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], last: str, result: str, exit_code: int
) -> None:
    (tmp_path / "test_other.py").write_text(OTHER)
    (tmp_path / "test_rest.py").write_text("def test_left_out():\n    raise AssertionError\n")
    (tmp_path / "test_edited.py").write_text(
        f"import pytest\ndef test_first():\n    pass\ndef test_last():\n    {last}\n"
    )
    # As when a worker takes over another one's test.
    (tmp_path / "conftest.py").write_text(
        "import pytest\n@pytest.hookimpl(hookwrapper=True)\ndef pytest_collection_modifyitems(items):\n    yield\n"
        "    items.sort(key=lambda item: item.name == 'test_last')\n"
    )
    report, code = run_with_budget(tmp_path, workers=1)
    assert code == exit_code
    assert report.sessions[0].outcomes.keys() == {
        "test_edited.py::test_first",
        "test_edited.py::test_last",
        "test_other.py::test_time_passes",
    }
    printed = capsys.readouterr().out
    assert "Of the tests that ran: " in printed
    assert "stopped early" not in printed
    assert report.incomplete(["test_edited.py"]) == (
        f"INCOMPLETE: 3 of 5 affected tests ran, {result}. 2 were not run; hosted CI runs them. "
        "Run them here with ALL_AFFECTED=1.",
        True,
    )


def test_a_crash_leaves_the_count_right_and_fails_the_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "test_other.py").write_text(OTHER)
    (tmp_path / "test_edited.py").write_text(
        "import os, pathlib, time\n"
        "def test_crashes():\n    while not pathlib.Path('time-is-up').exists(): time.sleep(0.01)\n    os._exit(1)\n"
    )
    report, code = run_with_budget(tmp_path, workers=2)
    assert code == 1
    assert report.failures == ["test_edited.py::test_crashes"]
    line, _ = report.incomplete(["test_edited.py"])
    assert "2 of 3 affected tests ran, 1 failed. 1 were not run" in line
    capsys.readouterr()


def test_edited_tests_that_did_not_run_are_named_first(tmp_path: Path) -> None:
    session = run.Session("unit", [], 1, tmp_path, collected=10, edited=3)
    session.outcomes = {"test_edited.py::test_a": "passed", "test_other.py::test_b": "passed"}
    report = run.Report([session], started=0.0)
    report.time_is_up = True
    line, edited_ran = report.incomplete(["test_edited.py"])
    assert line.startswith("INCOMPLETE: 2 tests in test files you edited did not run. 2 of 10 affected tests ran")
    assert not edited_ran
