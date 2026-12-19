"""Which affected tests run first when all of them would take longer than someone wants to wait.

First the tests in edited test files, which always run. Then the cheapest tests of every reason for which the map
selected some, so that each changed function is tried early. Then the rest, cheapest first.

``run.py`` writes the plan and, when the time is up, creates ``TIME_IS_UP`` beside it. A worker finishes the test it
runs and starts no other, except in edited test files. The tests it passes over have no result, so ``run.py`` counts
them as not run.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Collection, Iterable, Mapping
from dataclasses import asdict, dataclass
import json
from pathlib import Path

import pytest

from scripts.ci_test_sharding import worksteal_slice_sizes
from scripts.local_tests.run import TIME_IS_UP

PLAN = "plan.json"
TESTS_PER_REASON = 3
# CI records only the slower unit tests, so one without a record takes about this long.
UNRECORDED_SECONDS = 0.1


def module_of(test: str) -> str:
    return test.partition("::")[0]


@dataclass(frozen=True)
class Plan:
    edited: Collection[str]  # test modules
    early: Collection[str]  # tests

    @classmethod
    def load(cls, directory: Path) -> Plan:
        plan = json.loads((directory / PLAN).read_text())
        return cls(set(plan["edited"]), set(plan["early"]))

    def save(self, directory: Path) -> None:
        plan = {name: sorted(values) for name, values in asdict(self).items()}
        (directory / PLAN).write_text(json.dumps(plan))

    def turn(self, test: str) -> int:
        if module_of(test) in self.edited:
            return 0
        return 1 if test in self.early else 2


def cheapest_per_reason(reasons: Iterable[Collection[str]], seconds: Mapping[str, float]) -> set[str]:
    early: set[str] = set()
    for tests in reasons:
        early.update(sorted(tests, key=lambda test: (seconds.get(test, UNRECORDED_SECONDS), test))[:TESTS_PER_REASON])
    return early


def seconds_until(limit: float, plan: Plan, seconds: Mapping[str, float]) -> set[str]:
    """The tests that start before ``limit`` seconds of work are done, and those that run whatever the limit."""
    started, spent = set(), 0.0
    for test in sorted(seconds, key=lambda test: (plan.turn(test), seconds[test], test)):
        if spent >= limit and plan.turn(test):
            break
        started.add(test)
        spent += seconds[test]
    return started


def in_turn(
    tests: list[str], plan: Plan, seconds: Mapping[str, float], workers: int, shared: Collection[str]
) -> list[str]:
    """Order the tests so that every worker's share starts with the most urgent ones.

    pytest-xdist first gives each worker one consecutive slice; idle workers then take from the end of another slice.
    The tests of a module in ``shared`` stay together, because each worker that enters it builds its fixtures again.
    """
    blocks: dict[tuple[int, str], list[str]] = defaultdict(list)
    for test in tests:
        module = module_of(test)
        blocks[(plan.turn(test), module if module in shared else test)].append(test)
    cost = {key: sum(seconds.get(test, UNRECORDED_SECONDS) for test in block) for key, block in blocks.items()}
    sizes = worksteal_slice_sizes(item_count=len(tests), worker_count=workers)
    slices: list[list[str]] = [[] for _ in range(workers)]
    loads = [0.0] * workers
    for key in sorted(blocks, key=lambda key: (key[0], cost[key], key[1])):
        remaining = blocks[key]
        while remaining:
            open_slices = [index for index in range(workers) if len(slices[index]) < sizes[index]]
            index = min(open_slices, key=lambda index: (loads[index], index))
            taken = remaining[: sizes[index] - len(slices[index])]
            slices[index] += taken
            loads[index] += cost[key] * len(taken) / len(blocks[key])
            remaining = remaining[len(taken) :]
    return [test for part in slices for test in part]


class StopInTime:
    """pytest plugin for the workers."""

    def __init__(self, plan: Plan, directory: Path) -> None:
        self.plan = plan
        self.stop = directory / TIME_IS_UP

    @pytest.hookimpl(tryfirst=True)
    def pytest_runtest_protocol(self, item: pytest.Item, nextitem: pytest.Item | None) -> bool | None:
        if self.plan.turn(item.nodeid) == 0 or not self.stop.exists():
            return None
        # The test before this one left the fixtures that the two share.
        item.session._setupstate.teardown_exact(nextitem)
        return True
