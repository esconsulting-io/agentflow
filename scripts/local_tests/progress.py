"""pytest plugin for ``run.py``: report results as they arrive, and start the slowest tests first.

The xdist controller writes one JSON line per event to ``AGENTFLOW_TEST_EVENTS``. Workers order what they collected by
recorded duration: what earlier local runs measured, else CI's record. They drop the tests that ``run.py`` listed in
the file ``AGENTFLOW_TEST_DESELECT`` names.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from scripts.ci_test_sharding import (
    SERIAL_DURATIONS_PATH,
    UNIT_DURATIONS_PATH,
    RecordedDurations,
    front_load_slow_tests,
    modules_with_shared_fixtures,
)

DURATIONS_ENV = "AGENTFLOW_TEST_DURATIONS"
DESELECT_ENV = "AGENTFLOW_TEST_DESELECT"
EVENTS_ENV = "AGENTFLOW_TEST_EVENTS"


def recorded_seconds() -> dict[str, float]:
    seconds: dict[str, float] = {}
    for path in (SERIAL_DURATIONS_PATH, UNIT_DURATIONS_PATH):
        seconds.update(RecordedDurations.load(path).seconds)
    local = Path(os.environ[DURATIONS_ENV])
    if local.exists():
        seconds.update(json.loads(local.read_text()))
    return seconds


@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    if path := os.environ.get(DESELECT_ENV):
        unaffected = set(json.loads(Path(path).read_text()))
        config.hook.pytest_deselected(items=[item for item in items if item.nodeid in unaffected])
        items[:] = [item for item in items if item.nodeid not in unaffected]
    workers = int(os.environ.get("PYTEST_XDIST_WORKER_COUNT", "1"))
    by_id = {item.nodeid: item for item in items}
    if len(by_id) != len(items):
        return
    durations = RecordedDurations(default_seconds=0.0, seconds=recorded_seconds())
    ordered = front_load_slow_tests(
        nodeids=list(by_id),
        durations=durations,
        worker_count=workers,
        shared_modules=modules_with_shared_fixtures(items),
    )
    items[:] = [by_id[nodeid] for nodeid in ordered]


class _Events:
    # Without xdist this runs in the tests' own process, where one may have replaced json.dumps.
    encode = staticmethod(json.JSONEncoder().encode)

    def __init__(self, path: str) -> None:
        self.stream = open(path, "a", buffering=1)  # noqa: SIM115 - open for the whole session
        self.collected = False

    def write(self, **event: object) -> None:
        self.stream.write(self.encode(event) + "\n")

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, ids: list[str]) -> None:
        if not self.collected:
            self.collected = True
            self.write(event="collected", count=len(ids))

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        # A run in one process. The xdist controller collects nothing and does not get here.
        self.write(event="collected", count=len(session.items))

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self.write(event="error", id=report.nodeid, detail=report.longreprtext)

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        detail = report.longreprtext if report.failed else ""
        self.write(
            event="phase",
            id=report.nodeid,
            when=report.when,
            outcome="xfailed" if hasattr(report, "wasxfail") and report.skipped else report.outcome,
            seconds=round(report.duration, 3),
            detail=detail,
        )


def pytest_configure(config: pytest.Config) -> None:
    if not hasattr(config, "workerinput"):
        config.pluginmanager.register(_Events(os.environ[EVENTS_ENV]), "local-test-events")
