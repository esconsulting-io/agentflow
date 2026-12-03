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
    balanced_shard_assignments,
    fail_selected_skip,
    plan_serial_modules,
    unit_module_assignments,
)
from scripts.merge_ci_junit import merge_junit_reports
from scripts.refresh_ci_durations import recorded_durations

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


def test_durations_average_a_test_reported_by_several_runs(tmp_path: Path) -> None:
    module = tmp_path / "tests" / "integration" / "test_noisy.py"
    module.parent.mkdir(parents=True)
    module.write_text("", encoding="utf-8")
    junit_paths = []
    for run, seconds in enumerate(["4.0", "2.0"]):
        root = ET.Element("testsuites")
        suite = ET.SubElement(root, "testsuite", name="pytest")
        ET.SubElement(suite, "testcase", classname="tests.integration.test_noisy", name="test_noisy", time=seconds)
        ET.SubElement(suite, "testcase", classname="tests.integration.test_noisy", name="test_quick", time="0.5")
        junit_path = tmp_path / f"run-{run}.xml"
        ET.ElementTree(root).write(junit_path, encoding="utf-8", xml_declaration=True)
        junit_paths.append(junit_path)

    payload = recorded_durations(junit_paths=junit_paths, root_dir=tmp_path, threshold_seconds=1.0, record_modules=True)

    assert payload == {
        "default_seconds": 0.5,
        "seconds": {"tests/integration/test_noisy.py::test_noisy": 3.0},
        "modules": {"tests/integration/test_noisy.py": 3.5},
    }


def test_serial_durations_record_every_module_total(tmp_path: Path) -> None:
    module = tmp_path / "tests" / "integration" / "test_slow.py"
    module.parent.mkdir(parents=True)
    module.write_text("", encoding="utf-8")
    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite", name="pytest")
    for name, seconds in [("test_slow", "2.0"), ("test_fast", "0.25"), ("test_faster", "0.25")]:
        ET.SubElement(suite, "testcase", classname="tests.integration.test_slow", name=name, time=seconds)
    junit_path = tmp_path / "pytest-junit.xml"
    ET.ElementTree(root).write(junit_path, encoding="utf-8", xml_declaration=True)

    payload = recorded_durations(
        junit_paths=[junit_path], root_dir=tmp_path, threshold_seconds=1.0, record_modules=True
    )

    assert payload["modules"] == {"tests/integration/test_slow.py": 2.5}


def test_serial_durations_record_slow_tests_by_node_id(tmp_path: Path) -> None:
    module = tmp_path / "tests" / "integration" / "test_slow.py"
    module.parent.mkdir(parents=True)
    module.write_text("", encoding="utf-8")
    root = ET.Element("testsuites")
    suite = ET.SubElement(root, "testsuite", name="pytest")
    for classname, name, seconds in [
        ("tests.integration.test_slow", "test_module_level", "12.34"),
        ("tests.integration.test_slow.TestGrouped", "test_in_class[case]", "3.0"),
        ("tests.integration.test_slow", "test_fast", "0.2"),
        ("tests.integration.test_fast", "test_quick", "0.4"),
        ("tests.integration.test_removed", "test_gone", "40.0"),
    ]:
        ET.SubElement(suite, "testcase", classname=classname, name=name, time=seconds)
    junit_path = tmp_path / "pytest-junit.xml"
    ET.ElementTree(root).write(junit_path, encoding="utf-8", xml_declaration=True)
    (tmp_path / "tests" / "integration" / "test_fast.py").write_text("", encoding="utf-8")

    assert recorded_durations(junit_paths=[junit_path], root_dir=tmp_path, threshold_seconds=1.0) == {
        "default_seconds": 0.3,
        "seconds": {
            "tests/integration/test_slow.py::TestGrouped::test_in_class[case]": 3.0,
            "tests/integration/test_slow.py::test_module_level": 12.3,
        },
    }
