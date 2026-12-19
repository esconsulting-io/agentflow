"""Conservative pytest partitioning and skip enforcement for blocking CI."""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass, field, replace
from fnmatch import fnmatch
import json
import math
import os
from pathlib import Path, PurePath
import re
import zlib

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
class RecordedModule:
    """What ``seconds`` all tests of a module took together, their ``median``, and how many test functions it had."""

    seconds: float
    median: float
    functions: int


@dataclass(frozen=True)
class RecordedDurations:
    """Recorded test durations, refreshed from main by ``scripts/refresh_ci_durations.py``.

    ``seconds`` lists the slower tests. Any other test costs its module's median, and in a module recorded after no
    run ``default_seconds``, the median of all tests. ``modules`` lets serial shards be planned before anything is
    collected.
    """

    default_seconds: float
    seconds: Mapping[str, float]
    modules: Mapping[str, RecordedModule] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path) -> RecordedDurations:
        payload = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            default_seconds=float(payload["default_seconds"]),
            seconds=payload["seconds"],
            modules={module: RecordedModule(**record) for module, record in payload["modules"].items()},
        )

    def of(self, nodeid: str) -> float:
        if (seconds := self.seconds.get(nodeid)) is not None:
            return seconds
        module = self.modules.get(nodeid.split("::", 1)[0])
        return self.default_seconds if module is None else module.median

    def total(self, nodeids: Iterable[str]) -> float:
        return math.fsum(map(self.of, nodeids))

    def for_collected(self, nodeids: Iterable[str]) -> RecordedDurations:
        """Estimate renamed tests, so that a slow one does not count as fast until the next recording.

        When tests of a module have a record but were not collected, the module's collected tests without a record
        probably replaced them, and share their time equally. Every process must compute the same estimates, whatever
        its hash seed: workers collect in this order, and shards that disagree can leave a test on none of them.
        """

        collected = set(nodeids)
        new: dict[str, list[str]] = {}
        for nodeid in sorted(collected - self.seconds.keys()):
            new.setdefault(nodeid.split("::", 1)[0], []).append(nodeid)
        gone: dict[str, list[float]] = {}
        for nodeid, seconds in self.seconds.items():
            if nodeid not in collected:
                gone.setdefault(nodeid.split("::", 1)[0], []).append(seconds)
        estimates = {
            nodeid: max(self.of(nodeid), math.fsum(gone[module]) / len(tests))
            for module, tests in new.items()
            if module in gone
            for nodeid in tests
        }
        return replace(self, seconds={**self.seconds, **estimates})


def balanced_shard_assignments(
    *,
    nodeids: Iterable[str],
    durations: RecordedDurations,
    shard_total: int,
    initial_loads: Iterable[float] | None = None,
) -> dict[str, int]:
    """Place each node on the least-loaded shard, longest recorded duration first.

    The order depends only on (duration, node id) and ``initial_loads``, so
    every shard process computes the same assignment from the same collected tests.
    """

    loads = [0.0] * shard_total if initial_loads is None else list(initial_loads)
    assignments: dict[str, int] = {}
    weighted = sorted(
        ((durations.of(nodeid), nodeid) for nodeid in set(nodeids)),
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
        module_seconds[module] = module_seconds.get(module, 0.0) + durations.of(nodeid)
    return balanced_shard_assignments(
        nodeids=module_seconds,
        durations=RecordedDurations(default_seconds=0.0, seconds=module_seconds),
        shard_total=shard_total,
    )


SLOW_TEST_SECONDS = 1.0
# The most recorded time in one block of tests that share module fixtures: long enough to rarely repeat a fixture, short
# enough to even out the workers.
MODULE_BLOCK_SECONDS = 30.0


def worksteal_slice_sizes(*, item_count: int, worker_count: int) -> list[int]:
    """How many tests pytest-xdist's worksteal scheduler first sends each worker, in order.

    Mirrors ``WorkStealingScheduling.check_schedule``: every worker starts idle, and each in turn receives
    ``len(pending) // workers_remaining`` contiguous tests from the front of the collection.
    """

    sizes: list[int] = []
    remaining = item_count
    for index in range(worker_count):
        size = remaining // (worker_count - index)
        sizes.append(size)
        remaining -= size
    return sizes


def _slow_blocks(
    *, nodeids: list[str], durations: RecordedDurations, shared_modules: Set[str], slow_seconds: float
) -> list[list[str]]:
    """The slow tests, each alone or in a block of consecutive tests from a module in ``shared_modules``."""

    blocks: list[list[str]] = []
    modules: dict[str, list[str]] = {}
    for nodeid in nodeids:
        module = nodeid.split("::", 1)[0]
        if module in shared_modules:
            modules.setdefault(module, []).append(nodeid)
        elif durations.of(nodeid) >= slow_seconds:
            blocks.append([nodeid])
    for tests in modules.values():
        if all(durations.of(nodeid) < slow_seconds for nodeid in tests):
            continue
        blocks.append([])
        for nodeid in tests:
            if blocks[-1] and durations.total([*blocks[-1], nodeid]) > MODULE_BLOCK_SECONDS:
                blocks.append([])
            blocks[-1].append(nodeid)
    return blocks


def front_load_slow_tests(
    *,
    nodeids: list[str],
    durations: RecordedDurations,
    worker_count: int,
    slow_seconds: float = SLOW_TEST_SECONDS,
    shared_modules: Set[str] = frozenset(),
) -> list[str]:
    """Reorder ``nodeids`` so every worksteal worker starts its slice with its share of the slow tests.

    Worksteal sends each worker one contiguous slice and idle workers steal from the END of a busy worker's
    queue, so a slow test near the end of a slice starts last and leaves the other workers idle while it
    runs. Here the tests recorded at ``slow_seconds`` or more go to the slices longest first, each to the
    slice with the least slow time so far, at the front of that slice. Every other test keeps its
    collection order. The order depends only on the inputs, so every worker collects the same sequence.

    Every worker that enters a module of ``shared_modules`` builds that module's fixtures again. Such a module
    with a slow test moves in blocks of consecutive tests, not test by test.
    """

    if worker_count < 2 or len(nodeids) < worker_count:
        return list(nodeids)
    blocks = _slow_blocks(
        nodeids=nodeids, durations=durations, shared_modules=shared_modules, slow_seconds=slow_seconds
    )
    if not blocks:
        return list(nodeids)
    sizes = worksteal_slice_sizes(item_count=len(nodeids), worker_count=worker_count)
    loads = [0.0] * worker_count
    slices: list[list[str]] = [[] for _ in range(worker_count)]
    for block in sorted(blocks, key=lambda tests: (-durations.total(tests), tests[0])):
        remaining = block
        while remaining:
            room = [size - len(tests) for size, tests in zip(sizes, slices, strict=True)]
            # A block that fits in no slice is cut at the end of the emptiest one.
            length = min(len(remaining), max(room))
            index = min(
                (candidate for candidate in range(worker_count) if room[candidate] >= length),
                key=lambda candidate: (loads[candidate], candidate),
            )
            slices[index].extend(remaining[:length])
            loads[index] += durations.total(remaining[:length])
            remaining = remaining[length:]
    placed_ids = {nodeid for tests in slices for nodeid in tests}
    rest = iter(nodeid for nodeid in nodeids if nodeid not in placed_ids)
    ordered: list[str] = []
    for index, slow_in_slice in enumerate(slices):
        ordered.extend(slow_in_slice)
        ordered.extend(next(rest) for _ in range(sizes[index] - len(slow_in_slice)))
    return ordered


def modules_with_shared_fixtures(items: Iterable[pytest.Item]) -> frozenset[str]:
    """The test modules where a test uses a module-scoped or class-scoped fixture from the test tree."""

    return frozenset(
        item.nodeid.split("::", 1)[0]
        for item in items
        if isinstance(item, pytest.Function)
        and any(
            definition.scope in {"module", "class", "package"} and definition.baseid
            for definitions in item._fixtureinfo.name2fixturedefs.values()
            for definition in definitions
        )
    )


def _xdist_worker_count() -> int:
    """The worker count inside a pytest-xdist worker (which sets ``PYTEST_XDIST_WORKER_COUNT``), else 0."""

    try:
        return int(os.environ.get("PYTEST_XDIST_WORKER_COUNT", "0"))
    except ValueError:
        return 0


_TEST_FUNCTION = re.compile(r"^\s*(?:async\s+)?def\s+test", re.MULTILINE)


@dataclass(frozen=True)
class SerialPlan:
    """Which serial shard collects each test module.

    Whole modules go to one shard, so a shard imports only its own modules and
    collection stays proportional to the shard. A module heavier than half a
    shard's share is ``split``: every shard collects it, and its tests are
    balanced individually on top of the whole-module loads.
    """

    shard_total: int
    module_shards: Mapping[str, int]
    split_modules: frozenset[str]
    loads: tuple[float, ...]

    def shard_for_module(self, module: str) -> int | None:
        """The shard that collects ``module``; ``None`` when it is split across every shard.

        A module missing from the plan (created after planning) still lands on
        exactly one shard, chosen by a stable hash of its path.
        """

        if module in self.split_modules:
            return None
        shard = self.module_shards.get(module)
        return zlib.crc32(module.encode()) % self.shard_total if shard is None else shard


def count_test_functions(path: Path) -> int:
    try:
        return len(_TEST_FUNCTION.findall(path.read_text(encoding="utf-8")))
    except (OSError, UnicodeDecodeError):
        return 0


def estimated_module_seconds(*, module: str, root_path: Path, durations: RecordedDurations) -> float:
    """A module's recorded total plus its median for each test function added since, or the default for a new module."""

    functions = count_test_functions(root_path / module)
    recorded = durations.modules.get(module)
    if recorded is None:
        return durations.default_seconds * max(1, functions)
    return recorded.seconds + recorded.median * max(0, functions - recorded.functions)


def plan_serial_modules(*, module_seconds: Mapping[str, float], shard_total: int) -> SerialPlan:
    """Balance whole modules across shards, longest first, and split those heavier than half a share."""

    split_threshold = math.fsum(module_seconds.values()) / shard_total / 2 if shard_total > 1 else float("inf")
    split_modules = frozenset(module for module, seconds in module_seconds.items() if seconds > split_threshold)
    loads = [0.0] * shard_total
    module_shards: dict[str, int] = {}
    for module, seconds in sorted(
        ((module, seconds) for module, seconds in module_seconds.items() if module not in split_modules),
        key=lambda entry: (-entry[1], entry[0]),
    ):
        shard = min(range(shard_total), key=lambda index: (loads[index], index))
        module_shards[module] = shard
        loads[shard] += seconds
    return SerialPlan(
        shard_total=shard_total, module_shards=module_shards, split_modules=split_modules, loads=tuple(loads)
    )


def _is_test_module(path: PurePath, python_files: Iterable[str]) -> bool:
    return path.suffix == ".py" and any(fnmatch(path.name, pattern) for pattern in python_files)


def serial_test_modules(*, root_path: Path, python_files: Iterable[str], norecursedirs: Iterable[str]) -> list[str]:
    """Every serial test module under ``tests/`` that collection can reach, as root-relative POSIX paths."""

    patterns = tuple(python_files)
    skipped_directories = tuple(norecursedirs)
    modules: list[str] = []
    tests_root = root_path / "tests"
    for directory, subdirectories, files in os.walk(tests_root):
        relative_directory = PurePath(Path(directory).relative_to(root_path))
        subdirectories[:] = sorted(
            name
            for name in subdirectories
            if name != "__pycache__"
            and not any(fnmatch(name, pattern) for pattern in skipped_directories)
            and not is_parallel_test_path(relative_directory / name)
        )
        modules.extend(
            (relative_directory / name).as_posix() for name in files if _is_test_module(PurePath(name), patterns)
        )
    return sorted(modules)


_SERIAL_PLAN_KEY = pytest.StashKey[SerialPlan]()
_SERIAL_SPLIT_IDS_KEY = pytest.StashKey[list[str]]()


def _serial_plan(config: pytest.Config, shard_config: CIShardConfig) -> SerialPlan:
    plan = config.stash.get(_SERIAL_PLAN_KEY, None)
    if plan is None:
        durations = RecordedDurations.load(SERIAL_DURATIONS_PATH)
        root_path = Path(config.rootpath)
        modules = serial_test_modules(
            root_path=root_path,
            python_files=config.getini("python_files"),
            norecursedirs=config.getini("norecursedirs"),
        )
        plan = plan_serial_modules(
            module_seconds={
                module: estimated_module_seconds(module=module, root_path=root_path, durations=durations)
                for module in modules
            },
            shard_total=shard_config.serial_shard_total,
        )
        config.stash[_SERIAL_PLAN_KEY] = plan
    return plan


def serial_plan_record(config: pytest.Config) -> dict[str, object]:
    """The serial plan this process followed, for checking that every shard followed the same one.

    ``modules`` gives each module's shard, or ``None`` when it is split; ``split_ids`` lists every test of the split
    modules, whichever shard runs it.
    """

    plan = config.stash[_SERIAL_PLAN_KEY]
    return {
        "modules": {**plan.module_shards, **dict.fromkeys(sorted(plan.split_modules))},
        "split_ids": config.stash[_SERIAL_SPLIT_IDS_KEY],
    }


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
        if is_parallel_test_path(test_path):
            return True
        return True if _belongs_to_another_serial_shard(test_path, config) else None
    is_serial_directory = (
        len(test_path.parts) == 2
        and test_path.parts[0] == "tests"
        and collection_path.is_dir()
        and not is_parallel_test_path(test_path)
    )
    return True if is_serial_directory else None


def _belongs_to_another_serial_shard(test_path: PurePath, config: pytest.Config) -> bool:
    """Skip importing a serial test module that the shard plan gives to another shard."""

    shard_config = CIShardConfig.from_environment()
    if shard_config.serial_shard_total == 1 or not _is_test_module(test_path, config.getini("python_files")):
        return False
    shard = _serial_plan(config, shard_config).shard_for_module(test_path.as_posix())
    return shard is not None and shard != shard_config.serial_shard_index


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
        plan = _serial_plan(config, shard_config)
        module_shards = {item: plan.shard_for_module(item.nodeid.split("::", 1)[0]) for item in candidates}
        # Every shard collects the split modules, so each computes the same per-test placement.
        durations = RecordedDurations.load(SERIAL_DURATIONS_PATH).for_collected(item.nodeid for item in candidates)
        split_shards = balanced_shard_assignments(
            nodeids=(item.nodeid for item in candidates if module_shards[item] is None),
            durations=durations,
            shard_total=shard_config.serial_shard_total,
            initial_loads=plan.loads,
        )
        config.stash[_SERIAL_SPLIT_IDS_KEY] = sorted(split_shards)
        selected = [
            item
            for item in candidates
            if (split_shards[item.nodeid] if module_shards[item] is None else module_shards[item])
            == shard_config.serial_shard_index
        ]
    else:
        candidates = [item for item in items if is_parallel_test_path(item_paths[item])]
        durations = RecordedDurations.load(UNIT_DURATIONS_PATH).for_collected(item.nodeid for item in candidates)
        module_shards = unit_module_assignments(
            nodeids=(item.nodeid for item in candidates),
            durations=durations,
            shard_total=shard_config.unit_shard_total,
        )
        selected = [
            item for item in candidates if module_shards[item.nodeid.split("::", 1)[0]] == shard_config.unit_shard_index
        ]
    # Database runs that record their selection also spread the recorded long tail.
    if shard_config.mode == "unit" or config.pluginmanager.hasplugin("scripts.preflight_partitions"):
        by_nodeid = {item.nodeid: item for item in selected}
        if len(by_nodeid) == len(selected):
            selected = [
                by_nodeid[nodeid]
                for nodeid in front_load_slow_tests(
                    nodeids=[item.nodeid for item in selected],
                    durations=durations,
                    worker_count=_xdist_worker_count(),
                    shared_modules=modules_with_shared_fixtures(selected),
                )
            ]
    selected_ids = {id(item) for item in selected}
    deselected = [item for item in items if id(item) not in selected_ids]

    items[:] = selected
    config.hook.pytest_deselected(items=deselected)
    terminal_reporter = config.pluginmanager.get_plugin("terminalreporter")
    if terminal_reporter is not None:
        total_tests = len(selected) + len(deselected)
        terminal_reporter.write_line(
            f"CI partition {shard_config.partition_name}: selected {len(selected)} of {total_tests} collected tests"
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
