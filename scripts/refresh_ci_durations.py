"""Rebuild a CI partition's recorded durations from its shards' JUnit reports.

Download every ``ci-test-reports-<partition>-*`` artifact of one or more CI
runs, then pass their ``pytest-junit.xml`` files. A test reported by several
runs is recorded at its mean duration; run-to-run noise in a single run can
move a whole module's weight by tens of seconds, so averaging two or three
recent main runs balances the serial shards better::

    gh run download <run-id> -R esconsulting-io/agentflow -p 'ci-test-reports-serial-*' -D /tmp/serial-reports
    uv run python -m scripts.refresh_ci_durations serial /tmp/serial-reports/*/pytest-junit.xml

    gh run download <run-id> -R esconsulting-io/agentflow -p 'ci-test-reports-unit-*' -D /tmp/unit-reports
    uv run python -m scripts.refresh_ci_durations unit /tmp/unit-reports/*/pytest-junit.xml

Tests at or above the partition's threshold are recorded by node id; every
other test, including tests added after the refresh, is weighted with the mean
duration of the unrecorded tests. The serial partition also records each
module's summed test time, which plans its whole-module shards before
collection. Unit modules are balanced by their summed
test durations, so the unit threshold is low enough to capture modules made of
many sub-second tests. Node ids longer than ``MAX_RECORDED_NODEID_LENGTH``
(parametrized with whole documents) are weighted the same way to keep the file
reviewable. Reports from modules that no longer exist
are left out because those tests can no longer be collected.
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import xml.etree.ElementTree as ET

from scripts.ci_test_sharding import SERIAL_DURATIONS_PATH, UNIT_DURATIONS_PATH

ROOT_DIR = Path(__file__).resolve().parents[1]
# (output path, per-test recording threshold, whether to record per-module totals)
PARTITIONS = {
    "serial": (SERIAL_DURATIONS_PATH, 1.0, True),
    "unit": (UNIT_DURATIONS_PATH, 0.1, False),
}
MAX_RECORDED_NODEID_LENGTH = 500


def junit_nodeid(*, classname: str, name: str, root_dir: Path) -> str | None:
    """Rebuild the pytest node id from a JUnit ``classname`` such as ``tests.api.test_x.TestCase``.

    Returns ``None`` when no module under ``root_dir`` matches the classname.
    """

    parts = classname.split(".")
    for module_length in range(len(parts), 0, -1):
        module_path = Path(*parts[:module_length]).with_suffix(".py")
        if (root_dir / module_path).is_file():
            return "::".join([module_path.as_posix(), *parts[module_length:], name])
    return None


def recorded_durations(
    *, junit_paths: list[Path], root_dir: Path, threshold_seconds: float, record_modules: bool = False
) -> dict[str, object]:
    samples: dict[str, list[float]] = {}
    removed_modules: set[str] = set()
    for junit_path in junit_paths:
        for case in ET.parse(junit_path).getroot().iter("testcase"):
            nodeid = junit_nodeid(classname=case.attrib["classname"], name=case.attrib["name"], root_dir=root_dir)
            if nodeid is None:
                removed_modules.add(case.attrib["classname"])
                continue
            samples.setdefault(nodeid, []).append(float(case.attrib["time"]))
    if removed_modules:
        print(f"Left out tests from {len(removed_modules)} removed test classes or modules", file=sys.stderr)
    seconds = {nodeid: sum(values) / len(values) for nodeid, values in samples.items()}
    unrecorded = [value for value in seconds.values() if value < threshold_seconds]
    payload: dict[str, object] = {
        "default_seconds": round(sum(unrecorded) / len(unrecorded), 3) if unrecorded else threshold_seconds,
        "seconds": {
            nodeid: round(value, 1)
            for nodeid, value in sorted(seconds.items())
            if value >= threshold_seconds and len(nodeid) <= MAX_RECORDED_NODEID_LENGTH
        },
    }
    if record_modules:
        modules: dict[str, float] = {}
        for nodeid, value in seconds.items():
            module = nodeid.split("::", 1)[0]
            modules[module] = modules.get(module, 0.0) + value
        payload["modules"] = {module: round(value, 1) for module, value in sorted(modules.items())}
    return payload


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("partition", choices=sorted(PARTITIONS))
    parser.add_argument("junit_paths", nargs="+", type=Path)
    arguments = parser.parse_args()
    output_path, threshold_seconds, record_modules = PARTITIONS[arguments.partition]
    payload = recorded_durations(
        junit_paths=arguments.junit_paths,
        root_dir=ROOT_DIR,
        threshold_seconds=threshold_seconds,
        record_modules=record_modules,
    )
    output_path.write_text(json.dumps(payload, indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
