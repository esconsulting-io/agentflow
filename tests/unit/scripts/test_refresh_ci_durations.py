"""The daily refresh of the recorded test durations (``scripts/refresh_ci_durations.py``)."""

from pathlib import Path
from xml.sax.saxutils import quoteattr

import pytest

from scripts.ci_test_sharding import RecordedDurations, estimated_module_seconds
from scripts.refresh_ci_durations import refresh, write

WORKERS = 2
MODULES = [f"tests/integration/test_{name}.py" for name in "abcd"]


def _report(path: Path, seconds: dict[str, float]) -> None:
    cases = "".join(
        f"<testcase classname={quoteattr(module[:-3].replace('/', '.'))} name={quoteattr(name)} time='{value}'/>"
        for module, name, value in ((*nodeid.split("::"), value) for nodeid, value in seconds.items())
    )
    path.parent.mkdir(parents=True)
    path.write_text(f"<testsuites><testsuite>{cases}</testsuite></testsuites>")


def _add_case(report: Path, nodeid: str, seconds: float) -> None:
    module, name = nodeid.split("::")
    case = f"<testcase classname='{module[:-3].replace('/', '.')}' name='{name}' time='{seconds}'/>"
    report.write_text(report.read_text().replace("</testsuite>", f"{case}</testsuite>", 1))


def _runs(root: Path, *module_seconds: dict[str, float], shards: int = 2) -> list[Path]:
    """One run per mapping. Each module has two tests that share its seconds equally."""
    runs = []
    for number, seconds in enumerate(module_seconds):
        run = root / f"run-{number}"
        tests = {f"{module}::test_{case}": value / 2 for module, value in seconds.items() for case in (1, 2)}
        for shard in range(shards):
            part = dict(list(tests.items())[shard::shards])
            _report(run / f"ci-test-reports-integration-{shard + 1}" / "pytest-junit.xml", part)
        _report(run / "ci-test-reports-unit" / "pytest-junit.xml", {"tests/unit/test_u.py::test_1": 0.5})
        runs.append(run)
    return runs


@pytest.fixture
def recorded_repo(tmp_path: Path) -> Path:
    """A repository whose recorded durations say that every module costs the same."""
    root = tmp_path / "recorded_repo"
    for module in [*MODULES, "tests/unit/test_u.py"]:
        (root / module).parent.mkdir(parents=True, exist_ok=True)
        (root / module).write_text("def test_1(): ...\n\ndef test_2(): ...\n")
    (root / "scripts").mkdir()
    for name in ("ci_serial_durations.json", "ci_unit_durations.json"):
        write(root / "scripts" / name, RecordedDurations(default_seconds=1.0, seconds={}))
    return root


def _refresh(recorded_repo: Path, runs: list[Path]) -> bool:
    return refresh(runs=runs, root_dir=recorded_repo, min_gain=10.0, workers=WORKERS)


def _files(recorded_repo: Path) -> dict[str, str]:
    return {path.name: path.read_text() for path in (recorded_repo / "scripts").iterdir()}


# Planned as equals, a and c share a shard.
DRIFTED = {MODULES[0]: 60.0, MODULES[1]: 4.0, MODULES[2]: 60.0, MODULES[3]: 4.0}


def test_drifted_shards_are_recorded_at_the_median_and_then_stay(recorded_repo: Path, tmp_path: Path) -> None:
    slow_machine = {module: seconds * 3 for module, seconds in DRIFTED.items()}
    runs = _runs(tmp_path, DRIFTED, slow_machine, DRIFTED)

    assert _refresh(recorded_repo, runs)

    recorded = RecordedDurations.load(recorded_repo / "scripts" / "ci_serial_durations.json")
    assert {module: entry.seconds for module, entry in recorded.modules.items()} == DRIFTED
    assert recorded.of(f"{MODULES[0]}::test_1") == 30.0
    assert RecordedDurations.load(recorded_repo / "scripts" / "ci_unit_durations.json").of(
        "tests/unit/test_u.py::test_1"
    )
    before = _files(recorded_repo)
    assert not _refresh(recorded_repo, runs)
    assert _files(recorded_repo) == before


def test_only_the_tests_of_the_newest_run_are_recorded(recorded_repo: Path, tmp_path: Path) -> None:
    runs = _runs(tmp_path, DRIFTED, DRIFTED, DRIFTED)
    removed, added = f"{MODULES[1]}::test_removed", f"{MODULES[1]}::test_added"
    unit_removed, unit_added = "tests/unit/test_u.py::test_removed", "tests/unit/test_u.py::test_added"
    for run, serial, unit in ((runs[0], added, unit_added), *((run, removed, unit_removed) for run in runs[1:])):
        _add_case(run / "ci-test-reports-integration-1" / "pytest-junit.xml", serial, 20.0)
        _add_case(run / "ci-test-reports-unit" / "pytest-junit.xml", unit, 7.0)

    assert _refresh(recorded_repo, runs)

    recorded = RecordedDurations.load(recorded_repo / "scripts" / "ci_serial_durations.json")
    assert removed not in recorded.seconds
    assert recorded.seconds[added] == 20.0
    assert recorded.modules[MODULES[1]].seconds == DRIFTED[MODULES[1]] + 20.0
    unit_recorded = RecordedDurations.load(recorded_repo / "scripts" / "ci_unit_durations.json")
    assert unit_removed not in unit_recorded.seconds
    assert unit_recorded.seconds[unit_added] == 7.0


def test_a_small_gain_changes_nothing(recorded_repo: Path, tmp_path: Path) -> None:
    before = _files(recorded_repo)
    nearly_even = {MODULES[0]: 14.0, MODULES[1]: 10.0, MODULES[2]: 14.0, MODULES[3]: 10.0}

    assert not _refresh(recorded_repo, _runs(tmp_path, nearly_even, nearly_even, nearly_even))
    assert _files(recorded_repo) == before


def test_runs_with_another_number_of_shards_do_not_count(recorded_repo: Path, tmp_path: Path) -> None:
    before = _files(recorded_repo)
    newest = _runs(tmp_path / "new", DRIFTED, DRIFTED)
    older = _runs(tmp_path / "old", DRIFTED, DRIFTED, shards=3)

    assert not _refresh(recorded_repo, [*newest, *older])
    assert _files(recorded_repo) == before


def test_a_test_added_after_the_recording_costs_its_modules_median(recorded_repo: Path, tmp_path: Path) -> None:
    _refresh(recorded_repo, _runs(tmp_path, DRIFTED, DRIFTED, DRIFTED))
    recorded = RecordedDurations.load(recorded_repo / "scripts" / "ci_serial_durations.json")
    module = recorded_repo / MODULES[0]
    module.write_text(module.read_text() + "\ndef test_3(): ...\n")

    assert recorded.of(f"{MODULES[0]}::test_3") == 30.0
    assert estimated_module_seconds(module=MODULES[0], root_path=recorded_repo, durations=recorded) == 90.0
    # A new module has no median of its own: 30, 30, 2, 2, 30, 30, 2 and 2 s have the median 16 s.
    assert recorded.of("tests/integration/test_new.py::test_1") == 16.0
