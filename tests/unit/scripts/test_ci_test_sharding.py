import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from scripts.ci_test_sharding import (
    SERIAL_DURATIONS_PATH,
    UNIT_DURATIONS_PATH,
    CIShardConfig,
    RecordedDurations,
    RecordedModule,
    balanced_shard_assignments,
    fail_selected_skip,
    front_load_slow_tests,
    plan_serial_modules,
    unit_module_assignments,
    worksteal_slice_sizes,
)
from scripts.merge_ci_junit import merge_junit_reports

ROOT_DIR = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize(
    ("environment", "message"),
    [
        ({"CI_TEST_SHARD": "unknown"}, "CI_TEST_SHARD"),
        ({"CI_TEST_SHARD": "unit", "CI_UNIT_SHARD_TOTAL": "0"}, "CI_UNIT_SHARD_TOTAL"),
        (
            {"CI_TEST_SHARD": "unit", "CI_UNIT_SHARD_TOTAL": "2", "CI_UNIT_SHARD_INDEX": "2"},
            "CI_UNIT_SHARD_INDEX",
        ),
        ({"CI_FAIL_ON_SKIP": "sometimes"}, "CI_FAIL_ON_SKIP"),
        ({"CI_TEST_SHARD": "serial", "CI_SERIAL_SHARD_TOTAL": "0"}, "CI_SERIAL_SHARD_TOTAL"),
        (
            {"CI_TEST_SHARD": "serial", "CI_SERIAL_SHARD_TOTAL": "16", "CI_SERIAL_SHARD_INDEX": "16"},
            "CI_SERIAL_SHARD_INDEX",
        ),
    ],
)
def test_ci_shard_configuration_rejects_invalid_values(environment: dict[str, str], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        CIShardConfig.from_environment(environment)


def test_selected_runtime_skip_becomes_a_failure() -> None:
    report = SimpleNamespace(skipped=True, outcome="skipped", longrepr="missing database", when="setup")

    changed = fail_selected_skip(
        nodeid="tests/integration/test_contract.py::test_contract",
        report=report,
        enabled=True,
    )

    assert changed is True
    assert report.outcome == "failed"
    assert "missing database" in report.longrepr
    assert "blocking CI selected a test that skipped" in report.longrepr


def _write_junit(path: Path, *, name: str, tests: int, failures: int, duration: float) -> None:
    root = ET.Element("testsuites")
    suite = ET.SubElement(
        root,
        "testsuite",
        name=name,
        tests=str(tests),
        failures=str(failures),
        errors="0",
        skipped="0",
        time=str(duration),
    )
    ET.SubElement(suite, "testcase", name=f"{name}-case")
    path.parent.mkdir(parents=True)
    ET.ElementTree(root).write(path, encoding="utf-8", xml_declaration=True)


def test_merge_junit_reports_preserves_suites_and_aggregates_totals(tmp_path: Path) -> None:
    unit_report = tmp_path / "unit-1" / "pytest-junit.xml"
    serial_report = tmp_path / "serial" / "pytest-junit.xml"
    output_path = tmp_path / "pytest-junit.xml"
    _write_junit(unit_report, name="unit", tests=4, failures=0, duration=1.25)
    _write_junit(serial_report, name="serial", tests=3, failures=1, duration=2.5)

    merge_junit_reports(input_paths=[unit_report, serial_report], output_path=output_path)

    root = ET.parse(output_path).getroot()
    assert root.attrib == {
        "name": "agentflow-ci-shards",
        "tests": "7",
        "failures": "1",
        "errors": "0",
        "skipped": "0",
        "time": "3.750000",
    }
    assert [suite.attrib["name"] for suite in root.findall("testsuite")] == ["unit-1/unit", "serial/serial"]


def test_serial_shard_count_and_index_come_from_the_environment() -> None:
    config = CIShardConfig.from_environment(
        {"CI_TEST_SHARD": "serial", "CI_SERIAL_SHARD_TOTAL": "16", "CI_SERIAL_SHARD_INDEX": "15"}
    )

    assert (config.serial_shard_index, config.serial_shard_total) == (15, 16)
    assert config.partition_name == "serial-16-of-16"


def _collect_with_plugin(
    tmp_path: Path, files: dict[str, str], *, mode: str, extra_environment: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    for relative_path, source in files.items():
        module = tmp_path / relative_path
        module.parent.mkdir(parents=True, exist_ok=True)
        module.write_text(source, encoding="utf-8")
    return subprocess.run(
        [sys.executable, "-m", "pytest", "tests", "-p", "scripts.ci_test_sharding", "-p", "no:cacheprovider"]
        + ["--collect-only", "-q"],
        capture_output=True,
        text=True,
        cwd=tmp_path,
        env={
            "PYTHONPATH": str(ROOT_DIR),
            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1",
            "CI_TEST_SHARD": mode,
            "CI_UNIT_SHARD_TOTAL": "1",
            **(extra_environment or {}),
        },
    )


def test_serial_mode_never_enters_parallel_roots_and_collects_new_directories(tmp_path: Path) -> None:
    unreachable = "raise RuntimeError('serial collection entered a parallel root')\n"
    result = _collect_with_plugin(
        tmp_path,
        {
            "tests/unit/conftest.py": unreachable,
            "tests/unit/test_unit.py": "def test_unit():\n    pass\n",
            "tests/component/conftest.py": unreachable,
            "tests/integration/test_database.py": "def test_database():\n    pass\n",
            "tests/new_suite/test_new.py": "def test_new():\n    pass\n",
        },
        mode="serial",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert [line for line in result.stdout.splitlines() if "::" in line] == [
        "tests/integration/test_database.py::test_database",
        "tests/new_suite/test_new.py::test_new",
    ]


def test_unit_mode_never_enters_serial_directories(tmp_path: Path) -> None:
    unreachable = "raise RuntimeError('unit collection entered a serial directory')\n"
    result = _collect_with_plugin(
        tmp_path,
        {
            "tests/conftest.py": "",
            "tests/unit/test_unit.py": "def test_unit():\n    pass\n",
            "tests/component/test_component.py": "def test_component():\n    pass\n",
            "tests/integration/conftest.py": unreachable,
            "tests/new_suite/conftest.py": unreachable,
        },
        mode="unit",
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert sorted(line for line in result.stdout.splitlines() if "::" in line) == [
        "tests/component/test_component.py::test_component",
        "tests/unit/test_unit.py::test_unit",
    ]


def test_unit_shards_keep_modules_whole_and_balance_their_summed_durations() -> None:
    nodeids = [f"tests/unit/test_module_{module}.py::test_case_{case}" for module in range(12) for case in range(10)]
    durations = RecordedDurations(default_seconds=0.01, seconds={"tests/unit/test_module_0.py::test_case_0": 30.0})

    assignments = unit_module_assignments(nodeids=nodeids, durations=durations, shard_total=3)

    assert set(assignments) == {nodeid.split("::")[0] for nodeid in nodeids}
    heavy_shard = assignments["tests/unit/test_module_0.py"]
    assert [module for module, shard in assignments.items() if shard == heavy_shard] == ["tests/unit/test_module_0.py"]


class _FakeWorker:
    """Just enough of an xdist ``WorkerController`` for the worksteal scheduler's first distribution."""

    shutting_down = False

    def __init__(self) -> None:
        self.sent: list[int] = []

    def send_runtest_some(self, indices: list[int]) -> None:
        self.sent.extend(indices)


def _first_worksteal_slices(collection: list[str], worker_count: int) -> list[list[str]]:
    """The slices pytest-xdist's own worksteal scheduler sends each idle worker first."""

    from xdist.scheduler.worksteal import WorkStealingScheduling

    scheduler = WorkStealingScheduling.__new__(WorkStealingScheduling)
    workers = [_FakeWorker() for _ in range(worker_count)]
    scheduler.node2pending = {worker: [] for worker in workers}
    scheduler.pending = list(range(len(collection)))
    scheduler.collection = collection
    scheduler.steal_requested_from_node = None
    scheduler.check_schedule()
    return [[collection[index] for index in worker.sent] for worker in workers]


@pytest.mark.parametrize(("item_count", "worker_count"), [(100, 8), (101, 8), (7, 3), (16052, 8)])
def test_slice_sizes_match_the_worksteal_scheduler(item_count: int, worker_count: int) -> None:
    collection = [f"t{index}" for index in range(item_count)]

    slices = _first_worksteal_slices(collection, worker_count)

    assert [len(chunk) for chunk in slices] == worksteal_slice_sizes(item_count=item_count, worker_count=worker_count)


def test_every_worksteal_worker_starts_with_its_share_of_the_slow_tests() -> None:
    nodeids = [f"tests/unit/test_module_{module}.py::test_case_{case}" for module in range(10) for case in range(10)]
    slow = {nodeids[99]: 40.0, nodeids[98]: 20.0, nodeids[97]: 15.0, nodeids[96]: 10.0, nodeids[5]: 5.0}
    durations = RecordedDurations(default_seconds=0.01, seconds={**slow, nodeids[0]: 0.5})

    ordered = front_load_slow_tests(nodeids=nodeids, durations=durations, worker_count=4)
    slices = _first_worksteal_slices(ordered, 4)

    assert sorted(ordered) == sorted(nodeids)
    assert [chunk[0] for chunk in slices] == [nodeids[99], nodeids[98], nodeids[97], nodeids[96]]
    # The fifth slow test joins the slice with the least slow time, right behind its first test.
    assert slices[3][:2] == [nodeids[96], nodeids[5]]
    # Every other test keeps its collection order.
    assert [nodeid for nodeid in ordered if nodeid not in slow] == [nodeid for nodeid in nodeids if nodeid not in slow]


def test_renamed_slow_tests_start_first_before_they_are_recorded_again() -> None:
    # 2246552cf merged the sandbox tests under new names. They counted as fast, ran last, and left 14 workers idle.
    plain = [f"tests/integration/test_plain.py::test_{index}" for index in range(40)]
    renamed = [f"tests/integration/test_sandbox.py::test_new_{index}" for index in range(2)]
    kept = "tests/integration/test_sandbox.py::test_kept"
    recorded = RecordedDurations(
        default_seconds=0.1,
        seconds={
            "tests/integration/test_sandbox.py::test_old": 18.0,
            "tests/integration/test_sandbox.py::test_older": 12.0,
            "tests/integration/test_removed.py::test_old": 50.0,
            kept: 3.0,
            plain[7]: 9.0,
        },
    )
    nodeids = [*plain, kept, *renamed]

    durations = recorded.for_collected(nodeids)
    ordered = front_load_slow_tests(nodeids=nodeids, durations=durations, worker_count=4)

    assert {nodeid: durations.total([nodeid]) for nodeid in (*renamed, kept, plain[0])} == {
        **dict.fromkeys(renamed, 15.0),
        kept: 3.0,
        plain[0]: 0.1,
    }
    assert [chunk[0] for chunk in _first_worksteal_slices(ordered, 4)] == [*renamed, plain[7], kept]


def test_a_test_that_replaced_a_fast_one_still_costs_at_least_its_modules_median() -> None:
    recorded = RecordedDurations(
        default_seconds=0.1,
        seconds={"tests/integration/test_slow.py::test_old": 1.0},
        modules={"tests/integration/test_slow.py": RecordedModule(seconds=51.0, median=5.0, functions=11)},
    )
    new = "tests/integration/test_slow.py::test_new"

    assert recorded.for_collected([new]).of(new) == 5.0


def test_a_module_with_shared_fixtures_and_a_slow_test_stays_on_one_worker() -> None:
    shared = [f"tests/integration/test_shared.py::test_{index}" for index in range(8)]
    plain = [f"tests/integration/test_plain.py::test_{index}" for index in range(52)]
    durations = RecordedDurations(
        default_seconds=0.1, seconds=dict.fromkeys(shared[:5], 2.0) | dict.fromkeys(plain[:3], 4.0)
    )

    ordered = front_load_slow_tests(
        nodeids=[*plain, *shared],
        durations=durations,
        worker_count=4,
        shared_modules=frozenset({"tests/integration/test_shared.py"}),
    )
    slices = _first_worksteal_slices(ordered, 4)

    assert sorted(ordered) == sorted([*plain, *shared])
    assert slices[0][:8] == shared
    assert [chunk[0] for chunk in slices[1:]] == plain[:3]


def test_a_long_module_with_shared_fixtures_is_spread_in_blocks() -> None:
    shared = [f"tests/integration/test_shared.py::test_{index}" for index in range(36)]
    plain = [f"tests/integration/test_plain.py::test_{index}" for index in range(24)]
    durations = RecordedDurations(default_seconds=0.1, seconds=dict.fromkeys(shared, 5.0))

    ordered = front_load_slow_tests(
        nodeids=[*shared, *plain],
        durations=durations,
        worker_count=3,
        shared_modules=frozenset({"tests/integration/test_shared.py"}),
    )
    slices = _first_worksteal_slices(ordered, 3)

    blocks = [chunk[start : start + 6] for chunk in slices for start in (0, 6)]
    assert sorted(blocks) == sorted(shared[start : start + 6] for start in range(0, 36, 6))
    assert sorted(ordered) == sorted([*shared, *plain])


def test_front_loading_changes_nothing_without_several_workers_or_slow_tests() -> None:
    nodeids = [f"tests/unit/test_a.py::test_{index}" for index in range(20)]
    slow = RecordedDurations(default_seconds=0.01, seconds={nodeids[-1]: 30.0})
    fast = RecordedDurations(default_seconds=0.01, seconds={nodeids[-1]: 0.2})

    assert front_load_slow_tests(nodeids=nodeids, durations=slow, worker_count=0) == nodeids
    assert front_load_slow_tests(nodeids=nodeids, durations=slow, worker_count=1) == nodeids
    assert front_load_slow_tests(nodeids=nodeids, durations=fast, worker_count=8) == nodeids


def test_unit_mode_fails_on_a_serial_marker_under_a_parallel_root(tmp_path: Path) -> None:
    result = _collect_with_plugin(
        tmp_path,
        {
            "tests/unit/test_mixed.py": (
                "import pytest\n\n"
                "def test_pure():\n    pass\n\n"
                "@pytest.mark.database\n"
                "def test_needs_postgres():\n    pass\n"
            ),
        },
        mode="unit",
    )

    assert result.returncode == pytest.ExitCode.USAGE_ERROR, result.stdout + result.stderr
    assert "1 tests under the parallel roots (tests/component, tests/unit) carry a serial marker" in result.stderr
    assert "tests/unit/test_mixed.py::test_needs_postgres" in result.stderr
    assert "test_pure" not in result.stderr


_NODEIDS = [
    f"tests/integration/test_module_{module}.py::test_case_{case}" for module in range(30) for case in range(20)
]
_DURATIONS = RecordedDurations(
    default_seconds=0.2,
    seconds={nodeid: float(index % 37) for index, nodeid in enumerate(_NODEIDS) if index % 3 == 0},
)


@pytest.mark.parametrize("shard_total", [1, 6, 16])
def test_every_serial_test_lands_in_exactly_one_shard(shard_total: int) -> None:
    assignments = balanced_shard_assignments(nodeids=_NODEIDS, durations=_DURATIONS, shard_total=shard_total)

    assert set(assignments) == set(_NODEIDS)
    shards = [{nodeid for nodeid, shard in assignments.items() if shard == index} for index in range(shard_total)]
    assert sum(len(shard) for shard in shards) == len(_NODEIDS)
    assert set().union(*shards) == set(_NODEIDS)


def test_serial_shards_balance_recorded_durations() -> None:
    assignments = balanced_shard_assignments(nodeids=_NODEIDS, durations=_DURATIONS, shard_total=16)

    loads = [0.0] * 16
    for nodeid, shard in assignments.items():
        loads[shard] += _DURATIONS.seconds.get(nodeid, _DURATIONS.default_seconds)
    assert max(loads) - min(loads) <= max(_DURATIONS.seconds.values())


def test_serial_shard_assignment_is_identical_in_separate_processes() -> None:
    program = (
        "import json, random, sys\n"
        "from scripts.ci_test_sharding import RecordedDurations, balanced_shard_assignments\n"
        "nodeids, seconds = json.load(sys.stdin)\n"
        "random.shuffle(nodeids)\n"
        "durations = RecordedDurations(default_seconds=0.2, seconds=seconds)\n"
        "print(json.dumps(balanced_shard_assignments(nodeids=nodeids, durations=durations, shard_total=16)))\n"
    )
    payload = json.dumps([_NODEIDS, dict(_DURATIONS.seconds)])

    runs = [
        subprocess.run(
            [sys.executable, "-c", program],
            input=payload,
            capture_output=True,
            text=True,
            check=True,
            cwd=ROOT_DIR,
            env={"PYTHONHASHSEED": seed, "PYTHONPATH": str(ROOT_DIR)},
        ).stdout
        for seed in ("1", "2")
    ]

    assert json.loads(runs[0]) == json.loads(runs[1])
    assert json.loads(runs[0]) == balanced_shard_assignments(nodeids=_NODEIDS, durations=_DURATIONS, shard_total=16)


def test_plans_with_renamed_tests_are_identical_in_separate_processes() -> None:
    # Every shard and every xdist worker plans for itself. Shards that disagree can leave a test on none of them. The
    # modules lost the same uneven times in another order, so a sum that depends on order breaks their ties by rounding.
    lost = [round(1 + index * 0.7 % 9, 1) for index in range(40)]
    modules = [f"tests/integration/test_module_{module}.py" for module in range(12)]
    recorded = {
        f"{module}::test_old_{index}": lost[(index * 7 + offset) % len(lost)]
        for offset, module in enumerate(modules)
        for index in range(len(lost))
    }
    nodeids = [f"{module}::test_new_{index}" for module in modules for index in range(20)]
    # These modules lost no test: their new tests cost the recorded median, and the modules tie on their totals.
    medians = {
        f"tests/integration/test_grown_{index}.py": {"seconds": 0.7, "median": lost[index % 3], "functions": 1}
        for index in range(12)
    }
    nodeids += [f"{module}::test_new_{index}" for module in medians for index in range(20)]
    program = (
        "import json, sys\n"
        "from scripts.ci_test_sharding import (\n"
        "    RecordedDurations, RecordedModule, balanced_shard_assignments, front_load_slow_tests,\n"
        "    plan_serial_modules, unit_module_assignments)\n"
        "nodeids, seconds, medians = json.load(sys.stdin)\n"
        "modules = {module: RecordedModule(**record) for module, record in medians.items()}\n"
        "durations = RecordedDurations(default_seconds=0.2, seconds=seconds, modules=modules).for_collected(nodeids)\n"
        "totals = {module: durations.total(n for n in {*nodeids, *seconds} if n.startswith(module))\n"
        "          for module in {nodeid.split('::')[0] for nodeid in nodeids}}\n"
        "print(json.dumps({\n"
        "    'estimates': {nodeid: durations.of(nodeid) for nodeid in nodeids},\n"
        "    'totals': totals,\n"
        "    'whole modules': vars(plan_serial_modules(module_seconds=totals, shard_total=4))['module_shards'],\n"
        "    'serial': balanced_shard_assignments(nodeids=nodeids, durations=durations, shard_total=4),\n"
        "    'unit': unit_module_assignments(nodeids=nodeids, durations=durations, shard_total=4),\n"
        "    'order': front_load_slow_tests(nodeids=nodeids, durations=durations, worker_count=15),\n"
        "}))\n"
    )

    plans = [
        json.loads(
            subprocess.run(
                [sys.executable, "-c", program],
                input=json.dumps([nodeids, recorded, medians]),
                capture_output=True,
                text=True,
                check=True,
                cwd=ROOT_DIR,
                env={"PYTHONHASHSEED": str(seed), "PYTHONPATH": str(ROOT_DIR)},
            ).stdout
        )
        for seed in range(5)
    ]

    for part in plans[0]:
        assert all(plan[part] == plans[0][part] for plan in plans), part
    assert set(plans[0]["serial"]) == set(nodeids)
    assert [plans[0]["estimates"][f"{module}::test_new_0"] for module in medians] == [
        record["median"] for record in medians.values()
    ]


def test_serial_plan_keeps_modules_whole_and_splits_only_modules_heavier_than_half_a_share() -> None:
    module_seconds = {f"tests/integration/test_module_{index}.py": float(index % 7 + 1) for index in range(40)}
    module_seconds["tests/integration/test_heavy.py"] = 200.0

    plan = plan_serial_modules(module_seconds=module_seconds, shard_total=6)

    assert plan.split_modules == {"tests/integration/test_heavy.py"}
    assert plan.shard_for_module("tests/integration/test_heavy.py") is None
    assert set(plan.module_shards) == set(module_seconds) - plan.split_modules
    whole = sum(seconds for module, seconds in module_seconds.items() if module not in plan.split_modules)
    assert sum(plan.loads) == whole
    assert max(plan.loads) - min(plan.loads) <= max(
        seconds for module, seconds in module_seconds.items() if module not in plan.split_modules
    )


def test_serial_plan_places_an_unplanned_module_on_exactly_one_stable_shard() -> None:
    plan = plan_serial_modules(module_seconds={"tests/integration/test_known.py": 1.0}, shard_total=5)

    shard = plan.shard_for_module("tests/integration/test_added_later.py")

    assert shard is not None and 0 <= shard < 5
    assert plan.shard_for_module("tests/integration/test_added_later.py") == shard


def test_serial_shards_import_only_their_own_modules_and_together_collect_every_test(tmp_path: Path) -> None:
    files = {
        f"tests/integration/test_module_{index}.py": (
            f"import os\nopen(os.path.join(os.path.dirname(__file__), 'imported_{index}'), 'w').close()\n\n"
            + "".join(f"def test_case_{case}():\n    pass\n\n" for case in range(3))
        )
        for index in range(24)
    }
    # Heavier than half a shard's share: every shard collects it and takes some of its tests.
    files["tests/integration/test_heavy.py"] = "".join(f"def test_heavy_{case}():\n    pass\n\n" for case in range(40))
    collected: list[str] = []
    for shard_index in range(4):
        result = _collect_with_plugin(
            tmp_path,
            files,
            mode="serial",
            extra_environment={"CI_SERIAL_SHARD_INDEX": str(shard_index), "CI_SERIAL_SHARD_TOTAL": "4"},
        )
        assert result.returncode == pytest.ExitCode.OK, result.stdout + result.stderr
        shard_nodeids = [line for line in result.stdout.splitlines() if "::" in line]
        imported = sorted(path.name for path in (tmp_path / "tests" / "integration").glob("imported_*"))
        for marker in (tmp_path / "tests" / "integration").glob("imported_*"):
            marker.unlink()
        assert imported == sorted(
            {
                f"imported_{nodeid.split('_module_')[1].split('.py')[0]}"
                for nodeid in shard_nodeids
                if "_module_" in nodeid
            }
        )
        assert any(nodeid.startswith("tests/integration/test_heavy.py::") for nodeid in shard_nodeids)
        collected.extend(shard_nodeids)

    expected = sorted(
        [f"tests/integration/test_module_{index}.py::test_case_{case}" for index in range(24) for case in range(3)]
        + [f"tests/integration/test_heavy.py::test_heavy_{case}" for case in range(40)]
    )
    assert sorted(collected) == expected


@pytest.mark.parametrize("path", [SERIAL_DURATIONS_PATH, UNIT_DURATIONS_PATH], ids=["serial", "unit"])
def test_checked_in_durations_load(path: Path) -> None:
    durations = RecordedDurations.load(path)

    assert durations.default_seconds > 0
    assert all(nodeid.startswith("tests/") and "::" in nodeid for nodeid in durations.seconds)
    assert all(module.startswith("tests/") and module.endswith(".py") for module in durations.modules)
