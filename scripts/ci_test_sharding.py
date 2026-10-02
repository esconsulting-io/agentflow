"""Conservative pytest partitioning and skip enforcement for blocking CI."""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
import hashlib
import os
from pathlib import PurePath

import pytest

PARALLEL_TEST_ROOTS = frozenset({("tests", "component"), ("tests", "unit")})
SERIAL_MARKERS = frozenset({"api", "database", "e2e", "integration", "security", "smoke"})
SERIAL_MODULES = frozenset(
    {
        PurePath("tests/unit/endpoints/test_llm_endpoint_agent_attribution.py"),
        PurePath("tests/unit/framework/test_child_message_wakes.py"),
    }
)
VALID_SHARD_MODES = frozenset({"all", "serial", "unit"})
_TRUE_VALUES = frozenset({"1", "true", "yes"})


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


def unit_partition(test_path: PurePath, unit_shard_total: int) -> int:
    digest = hashlib.sha256(test_path.as_posix().encode()).digest()
    return int.from_bytes(digest[:8], byteorder="big") % unit_shard_total


def assigned_partition(
    *,
    test_path: PurePath,
    serial_paths: Collection[PurePath],
    unit_shard_total: int,
) -> str:
    if not is_parallel_test_path(test_path) or test_path in serial_paths:
        return "serial"
    return f"unit-{unit_partition(test_path, unit_shard_total)}"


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


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    shard_config = CIShardConfig.from_environment()
    if shard_config.mode == "all":
        return

    item_paths = {item: _item_path(item, config.rootpath) for item in items}
    collected_paths = set(item_paths.values())
    serial_paths = set(SERIAL_MODULES.intersection(collected_paths))
    serial_paths.update(
        {
            item_paths[item]
            for item in items
            if is_parallel_test_path(item_paths[item])
            and SERIAL_MARKERS.intersection(marker.name for marker in item.iter_markers())
        }
    )

    target_partition = "serial" if shard_config.mode == "serial" else f"unit-{shard_config.unit_shard_index}"
    selected: list[pytest.Item] = []
    deselected: list[pytest.Item] = []
    for item in items:
        partition = assigned_partition(
            test_path=item_paths[item],
            serial_paths=serial_paths,
            unit_shard_total=shard_config.unit_shard_total,
        )
        # Split whole modules across isolated jobs, never concurrent workers
        # sharing a database. The default still runs the entire serial suite.
        if (
            partition == "serial"
            and shard_config.mode == "serial"
            and unit_partition(item_paths[item], shard_config.serial_shard_total) != shard_config.serial_shard_index
        ):
            deselected.append(item)
            continue
        (selected if partition == target_partition else deselected).append(item)

    items[:] = selected
    config.hook.pytest_deselected(items=deselected)
    terminal_reporter = config.pluginmanager.get_plugin("terminalreporter")
    if terminal_reporter is not None:
        total_tests = len(selected) + len(deselected)
        terminal_reporter.write_line(
            f"CI partition {shard_config.partition_name}: selected {len(selected)} of {total_tests} "
            f"tests; {len(serial_paths)} modules reserved for the serial shard"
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
