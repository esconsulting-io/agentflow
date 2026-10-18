from pathlib import Path
from types import SimpleNamespace
import xml.etree.ElementTree as ET

import pytest

from scripts.ci_test_sharding import (
    CIShardConfig,
    fail_selected_skip,
)
from scripts.merge_ci_junit import merge_junit_reports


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
