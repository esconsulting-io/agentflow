"""pytest plugin for ``run.py``: report results as they arrive, and start the slowest tests first.

The xdist controller writes one JSON line per event to ``AGENTFLOW_TEST_EVENTS``. Workers order what they collected by
recorded duration: what earlier local runs measured, else CI's record. They drop the tests that ``run.py`` listed in
the file ``AGENTFLOW_TEST_DESELECT`` names.

With ``AGENTFLOW_TEST_SHORT_LIMITS`` a test that waits for something an edit broke fails after ``limit()``, not after
the five minutes of CI. Only the test function counts: fixtures may build a database first. A test that still computes
keeps the five minutes, because on a busy machine a healthy one can take more than ten times as long as on CI.
"""

from __future__ import annotations

from collections.abc import Iterator
import contextlib
import json
import os
from pathlib import Path
import signal
import time
from types import FrameType

import pytest
import pytest_timeout

from scripts.ci_test_sharding import (
    SERIAL_DURATIONS_PATH,
    UNIT_DURATIONS_PATH,
    RecordedDurations,
    front_load_slow_tests,
    modules_with_shared_fixtures,
)
from scripts.local_tests import budget

DURATIONS_ENV = "AGENTFLOW_TEST_DURATIONS"
DESELECT_ENV = "AGENTFLOW_TEST_DESELECT"
EVENTS_ENV = "AGENTFLOW_TEST_EVENTS"
SHORT_LIMITS_ENV = "AGENTFLOW_TEST_SHORT_LIMITS"
# The directory with the plan of budget.py, when there is more to run than there is time.
BUDGET_ENV = "AGENTFLOW_TEST_BUDGET"
# Seconds.
SHORTEST_LIMIT = 30
LIMIT_FACTOR = 5
CI_LIMIT = 300
# For cleaning up after a test that hit its limit, which can hang for the same reason.
CLEANUP_LIMIT = 30
# A test waits when it and the processes it started used less than this share of one CPU for this many seconds.
IDLE_SHARE = 0.1
IDLE_SECONDS = 10


def recorded_seconds() -> tuple[dict[str, float], dict[str, float]]:
    """What CI and earlier local runs measured. CI's record lists only the slower tests."""
    ci: dict[str, float] = {}
    for path in (SERIAL_DURATIONS_PATH, UNIT_DURATIONS_PATH):
        ci.update(RecordedDurations.load(path).seconds)
    local = Path(os.environ[DURATIONS_ENV])
    return ci, json.loads(local.read_text()) if local.exists() else {}


def limit(seconds: float) -> float:
    """How long a test may take that usually takes ``seconds``, unless it still computes."""
    return min(CI_LIMIT, max(SHORTEST_LIMIT, LIMIT_FACTOR * seconds))


def cpu_seconds(process: int) -> float:
    """What a process, its descendants and the children it waited for have used so far."""
    parents: dict[int, int] = {}
    used: dict[int, int] = {}
    for stat in Path("/proc").glob("[0-9]*/stat"):
        with contextlib.suppress(OSError):  # it ended
            fields = stat.read_text().rpartition(")")[2].split()
            parents[int(stat.parent.name)] = int(fields[1])
            used[int(stat.parent.name)] = sum(map(int, fields[11:15]))
    total, pending = 0, [process]
    while pending:
        current = pending.pop()
        total += used.get(current, 0)
        pending += [child for child, parent in parents.items() if parent == current]
    return total / os.sysconf("SC_CLK_TCK")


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
    ci, local = recorded_seconds()
    if SHORT_LIMITS_ENV in os.environ and config.getoption("timeout") == CI_LIMIT:
        limits = {name: limit(max(ci.get(name, 0.0), local.get(name, 0.0))) for name in by_id}
        config.pluginmanager.register(_ShortLimits(limits), "local-test-limits")
    if directory := os.environ.get(BUDGET_ENV):
        plan = budget.Plan.load(Path(directory))
        config.pluginmanager.register(budget.StopInTime(plan, Path(directory)), "local-test-budget")
        shared = modules_with_shared_fixtures(items)
        items[:] = [by_id[test] for test in budget.in_turn(list(by_id), plan, ci | local, workers, shared)]
        return
    durations = RecordedDurations(default_seconds=0.0, seconds=ci | local)
    ordered = front_load_slow_tests(
        nodeids=list(by_id),
        durations=durations,
        worker_count=workers,
        shared_modules=modules_with_shared_fixtures(items),
    )
    items[:] = [by_id[nodeid] for nodeid in ordered]


class _ShortLimits:
    def __init__(self, limits: dict[str, float]) -> None:
        self.limits = limits

    @pytest.hookimpl(hookwrapper=True)
    def pytest_runtest_call(self, item: pytest.Item) -> Iterator[None]:
        if item.get_closest_marker("timeout"):
            yield
            return
        self.restart(item, self.limits[item.nodeid])
        self.spare_while_busy(self.limits[item.nodeid])
        outcome = yield
        failed = outcome.excinfo  # type: ignore[attr-defined]
        self.restart(item, CLEANUP_LIMIT if failed and "from pytest-timeout" in str(failed[1]) else CI_LIMIT)

    @staticmethod
    def spare_while_busy(seconds: float) -> None:
        """Let the timer that ``restart()`` set fire only when the test waits, or has used up CI's limit."""
        fail = signal.getsignal(signal.SIGALRM)
        assert callable(fail), "pytest-timeout uses its signal method in these containers"
        started = time.monotonic()
        before: float | None = None

        def check(number: int, frame: FrameType | None) -> None:
            nonlocal before
            used = cpu_seconds(os.getpid())
            waits = before is not None and used - before < IDLE_SHARE * IDLE_SECONDS
            before = used
            if waits or time.monotonic() - started >= CI_LIMIT:
                fail(number, frame)
            else:
                signal.setitimer(signal.ITIMER_REAL, IDLE_SECONDS)

        signal.signal(signal.SIGALRM, check)
        signal.setitimer(signal.ITIMER_REAL, seconds - IDLE_SECONDS)

    @staticmethod
    def restart(item: pytest.Item, seconds: float) -> None:
        hook = item.config.hook
        hook.pytest_timeout_cancel_timer(item=item)
        settings = pytest_timeout.get_env_settings(item.config)._replace(timeout=seconds)
        hook.pytest_timeout_set_timer(item=item, settings=settings)


class _Events:
    # Without xdist this runs in the tests' own process, where one may have replaced json.dumps.
    encode = staticmethod(json.JSONEncoder().encode)

    def __init__(self, path: str) -> None:
        self.stream = open(path, "a", buffering=1)  # noqa: SIM115 - open for the whole session
        self.collected = False

    def write(self, **event: object) -> None:
        self.stream.write(self.encode(event) + "\n")

    def write_collected(self, ids: list[str]) -> None:
        directory = os.environ.get(BUDGET_ENV)
        edited = budget.Plan.load(Path(directory)).edited if directory else ()
        in_edited = sum(budget.module_of(test) in edited for test in ids)
        self.write(event="collected", count=len(ids), edited=in_edited)

    @pytest.hookimpl(optionalhook=True)
    def pytest_xdist_node_collection_finished(self, ids: list[str]) -> None:
        if not self.collected:
            self.collected = True
            self.write_collected(ids)

    def pytest_collection_finish(self, session: pytest.Session) -> None:
        # A run in one process. The xdist controller collects nothing and does not get here.
        self.write_collected([item.nodeid for item in session.items])

    def pytest_collectreport(self, report: pytest.CollectReport) -> None:
        if report.failed:
            self.write(event="error", id=report.nodeid, detail=report.longreprtext)

    def pytest_runtest_logstart(self, nodeid: str) -> None:
        self.write(event="start", id=nodeid)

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
