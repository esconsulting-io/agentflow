"""Aggregate inside each pytest worker, without parameters or fixture values."""

from collections import Counter
import json
import os
from pathlib import Path
import time
import uuid

import pytest

modules = Counter()
fixtures = Counter()
phases = Counter()


@pytest.hookimpl(hookwrapper=True)
def pytest_fixture_setup(fixturedef):
    start = time.monotonic()
    yield
    fixtures[fixturedef.argname] += time.monotonic() - start


def pytest_runtest_logreport(report):
    if hasattr(report, "worker_id"):  # xdist controller receives a duplicate
        return
    phases[report.when] += report.duration
    modules[report.nodeid.split("::", 1)[0]] += report.duration


def pytest_sessionfinish():
    if report := os.getenv("PREFLIGHT_SUITE_PHASES"):
        Path(report).write_text(json.dumps(phases))
    elif modules:
        path = Path(os.environ["PREFLIGHT_PROFILES"]) / f"{uuid.uuid4().hex}.json"
        path.write_text(json.dumps({"modules": modules, "fixtures": fixtures, "phases": phases}))
