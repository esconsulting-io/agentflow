"""Rewrite the recorded test durations from the reports of several CI runs, when that would shorten the shards.

``.github/workflows/test-durations.yml`` runs this every day on main's latest green runs. Each directory holds the
artifacts of one run::

    gh run download <run-id> -p 'ci-test-reports-*' -D runs/<run-id>
    uv run python -m scripts.refresh_ci_durations runs/*

The tests of the newest run are recorded, each at its median over the runs, so one slow machine does not move it and a
test that was removed or renamed since the older runs is left out. The files change only when new durations would take
at least ``--min-gain`` seconds per worker off the busiest integration shard, so ordinary noise changes nothing.
"""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping
import json
import math
from pathlib import Path
from statistics import median
import xml.etree.ElementTree as ET

from scripts.ci_test_sharding import (
    SERIAL_DURATIONS_PATH,
    UNIT_DURATIONS_PATH,
    RecordedDurations,
    RecordedModule,
    balanced_shard_assignments,
    count_test_functions,
    estimated_module_seconds,
    plan_serial_modules,
)

ROOT_DIR = Path(__file__).resolve().parents[1]
INTEGRATION_REPORTS = "ci-test-reports-integration-*/pytest-junit.xml"
UNIT_REPORT = "ci-test-reports-unit/pytest-junit.xml"
MIN_RUNS = 3
# The shortest duration that is listed test by test. Unit tests are shorter, and there are many more of them.
SERIAL_LISTED_SECONDS = 1.0
UNIT_LISTED_SECONDS = 0.1
# Tests parametrized with whole documents count as their module's median, to keep the files reviewable.
MAX_LISTED_NODEID_LENGTH = 500


def junit_nodeid(*, classname: str, name: str, root_dir: Path) -> str | None:
    """The pytest node id of a JUnit test case, or ``None`` when its module no longer exists."""

    parts = classname.split(".")
    for length in range(len(parts), 0, -1):
        module = Path(*parts[:length]).with_suffix(".py")
        if (root_dir / module).is_file():
            return "::".join([module.as_posix(), *parts[length:], name])
    return None


def median_seconds(*, reports_by_run: Iterable[Iterable[Path]], root_dir: Path) -> dict[str, float]:
    """Each test of the first, newest run at its median over all runs that have it."""

    samples: dict[str, list[float]] = {}
    for index, reports in enumerate(reports_by_run):
        for report in reports:
            for case in ET.parse(report).getroot().iter("testcase"):
                nodeid = junit_nodeid(classname=case.attrib["classname"], name=case.attrib["name"], root_dir=root_dir)
                if nodeid is not None and (index == 0 or nodeid in samples):
                    samples.setdefault(nodeid, []).append(float(case.attrib["time"]))
    return {nodeid: median(values) for nodeid, values in sorted(samples.items())}


def record(*, seconds: Mapping[str, float], root_dir: Path, listed_seconds: float) -> RecordedDurations:
    """List the slow tests, and every test of a module whose median is slow: there, an unlisted test is a new one."""

    by_module: dict[str, list[float]] = {}
    for nodeid, value in seconds.items():
        by_module.setdefault(nodeid.split("::", 1)[0], []).append(value)
    modules = {
        module: RecordedModule(
            seconds=round(math.fsum(values), 1),
            median=round(median(values), 3),
            functions=count_test_functions(root_dir / module),
        )
        for module, values in by_module.items()
    }
    return RecordedDurations(
        default_seconds=round(median(seconds.values()), 3),
        seconds={
            nodeid: round(value, 1)
            for nodeid, value in seconds.items()
            if len(nodeid) <= MAX_LISTED_NODEID_LENGTH
            and max(value, modules[nodeid.split("::", 1)[0]].median) >= listed_seconds
        },
        modules=modules,
    )


def busiest_shard_seconds(
    *, planned_with: RecordedDurations, measured: Mapping[str, float], root_dir: Path, shard_total: int
) -> float:
    """The measured test time of the busiest shard when the shards are planned with ``planned_with``."""

    modules = sorted({nodeid.split("::", 1)[0] for nodeid in measured})
    plan = plan_serial_modules(
        module_seconds={
            module: estimated_module_seconds(module=module, root_path=root_dir, durations=planned_with)
            for module in modules
        },
        shard_total=shard_total,
    )
    split = balanced_shard_assignments(
        nodeids=(nodeid for nodeid in measured if nodeid.split("::", 1)[0] in plan.split_modules),
        durations=planned_with,
        shard_total=shard_total,
        initial_loads=plan.loads,
    )
    loads = [0.0] * shard_total
    for nodeid, seconds in measured.items():
        loads[split[nodeid] if nodeid in split else plan.module_shards[nodeid.split("::", 1)[0]]] += seconds
    return max(loads)


def write(path: Path, durations: RecordedDurations) -> None:
    """One line per test and module, so a refresh stays readable as a diff."""

    def section(rows: Mapping[str, object]) -> str:
        return ",\n".join(f"  {json.dumps(key)}: {json.dumps(value)}" for key, value in sorted(rows.items()))

    modules = {module: vars(recorded) for module, recorded in durations.modules.items()}
    path.write_text(
        f'{{\n "default_seconds": {durations.default_seconds},\n'
        f' "seconds": {{\n{section(durations.seconds)}\n }},\n "modules": {{\n{section(modules)}\n }}\n}}\n',
        encoding="utf-8",
    )


def refresh(*, runs: list[Path], root_dir: Path, min_gain: float, workers: int) -> bool:
    """Rewrite both duration files under ``root_dir`` if that pays off. ``runs`` starts with the newest run."""

    reports = [sorted(run.glob(INTEGRATION_REPORTS)) for run in runs]
    shard_total = len(reports[0])
    # A run from before the number of shards changed says little about today's shards.
    usable = [index for index, found in enumerate(reports) if found and len(found) == shard_total]
    if len(usable) < MIN_RUNS:
        print(f"Only {len(usable)} runs match the newest run's {shard_total} shards; {MIN_RUNS} are needed.")
        return False

    serial_path, unit_path = (root_dir / "scripts" / path.name for path in (SERIAL_DURATIONS_PATH, UNIT_DURATIONS_PATH))
    measured = median_seconds(reports_by_run=(reports[index] for index in usable), root_dir=root_dir)
    serial = record(seconds=measured, root_dir=root_dir, listed_seconds=SERIAL_LISTED_SECONDS)
    now, then = (
        busiest_shard_seconds(planned_with=durations, measured=measured, root_dir=root_dir, shard_total=shard_total)
        / workers
        for durations in (RecordedDurations.load(serial_path), serial)
    )
    print(
        f"Busiest of {shard_total} integration shards: {now:.0f} s of tests per worker as planned now, "
        f"{then:.0f} s with durations from {len(usable)} runs."
    )
    if now - then < min_gain:
        print(f"The gain is below {min_gain:.0f} s, so the recorded durations stay.")
        return False
    unit = median_seconds(reports_by_run=([runs[index] / UNIT_REPORT] for index in usable), root_dir=root_dir)
    write(serial_path, serial)
    write(unit_path, record(seconds=unit, root_dir=root_dir, listed_seconds=UNIT_LISTED_SECONDS))
    return True


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("runs", nargs="+", type=Path, help="one directory of artifacts per CI run, newest first")
    parser.add_argument("--min-gain", type=float, default=10.0, help="seconds per worker")
    parser.add_argument("--workers", type=int, default=15, help="pytest workers on each integration shard")
    options = parser.parse_args()
    refresh(runs=options.runs, root_dir=ROOT_DIR, min_gain=options.min_gain, workers=options.workers)


if __name__ == "__main__":
    main()
