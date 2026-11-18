"""Conservative pytest partitioning and skip enforcement for blocking CI."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
import json
import os
from pathlib import Path, PurePath

import pytest

PARALLEL_TEST_ROOTS = frozenset({("tests", "component"), ("tests", "unit")})
SERIAL_MARKERS = frozenset({"api", "database", "e2e", "integration"})
VALID_SHARD_MODES = frozenset({"all", "serial", "unit"})
_TRUE_VALUES = frozenset({"1", "true", "yes"})
SERIAL_DURATIONS_PATH = Path(__file__).with_name("ci_serial_durations.json")
UNIT_DURATIONS_PATH = Path(__file__).with_name("ci_unit_durations.json")


@dataclass(frozen=True)
class CIShardConfig:
    mode: str
    unit_shard_index: int
    unit_shard_total: int
    fail_on_skip: bool
    serial_shard_index: int = 0
    serial_shard_total: int = 1

    @classmethod
    def from_environment(cls, environment: Mapping[str, str] = os.environ) -> CIShardConfig:
        mode = environment.get("CI_TEST_SHARD", "all")
        if mode not in VALID_SHARD_MODES:
            raise ValueError(f"CI_TEST_SHARD must be one of {sorted(VALID_SHARD_MODES)}, got {mode!r}")

        try:
            unit_shard_index = int(environment.get("CI_UNIT_SHARD_INDEX", "0"))
            unit_shard_total = int(environment.get("CI_UNIT_SHARD_TOTAL", "2"))
        except ValueError as exc:
            raise ValueError("CI unit shard index and total must be integers") from exc

        if unit_shard_total < 1:
            raise ValueError("CI_UNIT_SHARD_TOTAL must be at least 1")
        if not 0 <= unit_shard_index < unit_shard_total:
            raise ValueError(
                f"CI_UNIT_SHARD_INDEX must be between 0 and {unit_shard_total - 1}, got {unit_shard_index}"
            )

        try:
            serial_shard_index = int(environment.get("CI_SERIAL_SHARD_INDEX", "0"))
            serial_shard_total = int(environment.get("CI_SERIAL_SHARD_TOTAL", "1"))
        except ValueError as exc:
            raise ValueError("CI serial shard index and total must be integers") from exc
        if serial_shard_total < 1:
            raise ValueError("CI_SERIAL_SHARD_TOTAL must be at least 1")
        if not 0 <= serial_shard_index < serial_shard_total:
            raise ValueError(
                f"CI_SERIAL_SHARD_INDEX must be between 0 and {serial_shard_total - 1}, got {serial_shard_index}"
            )

        fail_on_skip_value = environment.get("CI_FAIL_ON_SKIP", "1").strip().lower()
        if fail_on_skip_value not in _TRUE_VALUES | {"0", "false", "no"}:
            raise ValueError("CI_FAIL_ON_SKIP must be a boolean value")

        return cls(
            mode=mode,
            unit_shard_index=unit_shard_index,
            unit_shard_total=unit_shard_total,
            fail_on_skip=fail_on_skip_value in _TRUE_VALUES,
            serial_shard_index=serial_shard_index,
            serial_shard_total=serial_shard_total,
        )

    @property
    def partition_name(self) -> str:
        if self.mode == "serial" and self.serial_shard_total > 1:
            return f"serial-{self.serial_shard_index + 1}-of-{self.serial_shard_total}"
        if self.mode != "unit":
            return self.mode
        return f"unit-{self.unit_shard_index + 1}-of-{self.unit_shard_total}"


def is_parallel_test_path(test_path: PurePath) -> bool:
    return len(test_path.parts) >= 2 and test_path.parts[:2] in PARALLEL_TEST_ROOTS


@dataclass(frozen=True)
class RecordedDurations:
    """Recorded test durations; tests absent from ``seconds`` cost ``default_seconds``."""

    default_seconds: float
    seconds: Mapping[str, float]

    @classmethod
    def load(cls, path: Path) -> RecordedDurations:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return cls(default_seconds=float(payload["default_seconds"]), seconds=payload["seconds"])


def balanced_shard_assignments(
    *, nodeids: Iterable[str], durations: RecordedDurations, shard_total: int
) -> dict[str, int]:
    """Place each node on the least-loaded shard, longest recorded duration first.

    The order depends only on (duration, node id), so every shard process
    computes the same assignment from the same collected tests.
    """

    loads = [0.0] * shard_total
    assignments: dict[str, int] = {}
    weighted = sorted(
        ((durations.seconds.get(nodeid, durations.default_seconds), nodeid) for nodeid in set(nodeids)),
        key=lambda entry: (-entry[0], entry[1]),
    )
    for seconds, nodeid in weighted:
        shard = min(range(shard_total), key=lambda index: (loads[index], index))
        assignments[nodeid] = shard
        loads[shard] += seconds
    return assignments


def unit_module_assignments(
    *, nodeids: Iterable[str], durations: RecordedDurations, shard_total: int
) -> dict[str, int]:
    """Balance whole test modules across unit shards by their summed recorded test durations.

    Modules stay whole so module-scoped fixtures and in-module ordering behave
    exactly as in a single run.
    """

    module_seconds: dict[str, float] = {}
    for nodeid in nodeids:
        module = nodeid.split("::", 1)[0]
        module_seconds[module] = module_seconds.get(module, 0.0) + durations.seconds.get(
            nodeid, durations.default_seconds
        )
    return balanced_shard_assignments(
        nodeids=module_seconds,
        durations=RecordedDurations(default_seconds=0.0, seconds=module_seconds),
        shard_total=shard_total,
    )


def _item_path(item: pytest.Item, root_path: PurePath) -> PurePath:
    try:
        return PurePath(item.path.relative_to(root_path))
    except ValueError:
        return PurePath(item.path)


def pytest_configure(config: pytest.Config) -> None:  # noqa: ARG001 - pytest hook signature
    try:
        CIShardConfig.from_environment()
    except ValueError as exc:
        raise pytest.UsageError(str(exc)) from exc


def pytest_ignore_collect(collection_path: Path, config: pytest.Config) -> bool | None:
    """Keep serial jobs out of the parallel roots and unit jobs out of every other test directory.

    Every directory under ``tests/`` other than the parallel roots, including new ones, is serial.
    """

    mode = CIShardConfig.from_environment().mode
    if mode == "all":
        return None
    try:
        test_path = PurePath(collection_path.relative_to(config.rootpath))
    except ValueError:
        return None
    if mode == "serial":
        return True if is_parallel_test_path(test_path) else None
    is_serial_directory = (
        len(test_path.parts) == 2
        and test_path.parts[0] == "tests"
        and collection_path.is_dir()
        and not is_parallel_test_path(test_path)
    )
    return True if is_serial_directory else None


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    shard_config = CIShardConfig.from_environment()
    if shard_config.mode == "all":
        return

    item_paths = {item: _item_path(item, config.rootpath) for item in items}
    # Serial-marked tests under a parallel root would run in neither partition.
    misplaced = sorted(
        item.nodeid
        for item in items
        if is_parallel_test_path(item_paths[item])
        and SERIAL_MARKERS.intersection(marker.name for marker in item.iter_markers())
    )
    if misplaced:
        roots = ", ".join(sorted("/".join(root) for root in PARALLEL_TEST_ROOTS))
        raise pytest.UsageError(
            f"{len(misplaced)} tests under the parallel roots ({roots}) carry a serial marker "
            f"({', '.join(sorted(SERIAL_MARKERS))}). The unit shards have no PostgreSQL or Redis and the serial "
            "jobs never collect those roots, so move each module under tests/integration/ "
            "(or drop a marker the test does not need):\n  " + "\n  ".join(misplaced)
        )

    # Split serial tests across isolated jobs, never concurrent workers sharing
    # a database. The default still runs the entire serial suite.
    if shard_config.mode == "serial":
        candidates = [item for item in items if not is_parallel_test_path(item_paths[item])]
        shards = balanced_shard_assignments(
            nodeids=(item.nodeid for item in candidates),
            durations=RecordedDurations.load(SERIAL_DURATIONS_PATH),
            shard_total=shard_config.serial_shard_total,
        )
        selected = [item for item in candidates if shards[item.nodeid] == shard_config.serial_shard_index]
    else:
        candidates = [item for item in items if is_parallel_test_path(item_paths[item])]
        module_shards = unit_module_assignments(
            nodeids=(item.nodeid for item in candidates),
            durations=RecordedDurations.load(UNIT_DURATIONS_PATH),
            shard_total=shard_config.unit_shard_total,
        )
        selected = [
            item for item in candidates if module_shards[item.nodeid.split("::", 1)[0]] == shard_config.unit_shard_index
        ]
    selected_ids = {id(item) for item in selected}
    deselected = [item for item in items if id(item) not in selected_ids]

    items[:] = selected
    config.hook.pytest_deselected(items=deselected)
    terminal_reporter = config.pluginmanager.get_plugin("terminalreporter")
    if terminal_reporter is not None:
        total_tests = len(selected) + len(deselected)
        terminal_reporter.write_line(
            f"CI partition {shard_config.partition_name}: selected {len(selected)} of {total_tests} tests"
        )


def fail_selected_skip(*, nodeid: str, report: pytest.TestReport, enabled: bool) -> bool:
    """Convert a selected runtime skip into a failure and report whether it changed."""

    if not enabled or not report.skipped or hasattr(report, "wasxfail"):
        return False

    original_reason = str(report.longrepr)
    report.outcome = "failed"
    report.longrepr = (
        f"{nodeid}: blocking CI selected a test that skipped during {report.when}. "
        "Move optional probes behind an excluded marker or provision their required fixture.\n"
        f"Original skip: {original_reason}"
    )
    return True


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo):  # noqa: ARG001 - pytest hook signature
    """Turn unexpected runtime skips into blocking failures.

    Marker selection must keep optional probes out of blocking CI. Once a test
    is selected, a missing fixture, service, or seeded row is a broken CI
    contract rather than a successful result.
    """

    outcome = yield
    report = outcome.get_result()
    fail_selected_skip(
        nodeid=item.nodeid,
        report=report,
        enabled=CIShardConfig.from_environment().fail_on_skip,
    )
