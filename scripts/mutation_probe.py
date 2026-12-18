"""Measure one fresh pytest process and distinguish test failures from broken runs."""

import json
import os
from pathlib import Path
import time

import pytest

_finished = _started = 0.0
_failed = False
_invalid = False


@pytest.hookimpl(tryfirst=True)
def pytest_runtestloop():
    global _started
    _started = time.monotonic()


def _observed_failure(error):
    if isinstance(error, AssertionError):
        return True
    if isinstance(error, pytest.fail.Exception):
        return str(error).startswith("DID NOT RAISE ")
    name = f"{type(error).__module__}.{type(error).__qualname__}"
    return os.environ.get("MUTATION_FAILURE") in (name, f"{name}: {error}")


@pytest.hookimpl(wrapper=True, tryfirst=True)
def pytest_runtest_makereport(call):
    global _failed, _invalid
    report = yield
    # A catalogued QRY-2 assertion can accompany a failed call. It can never
    # kill a mutant by itself or excuse a second teardown error.
    site = os.environ.get("MUTATION_NESTED_LEASE_SITE")
    if site and _failed and report.when == "teardown" and report.failed and call.excinfo is not None:
        error = call.excinfo.value
        if (
            isinstance(error, pytest.fail.Exception)
            and str(error).startswith("Nested tenant session (QRY-2):")
            and str(error).splitlines()[1:] == [f"    {site}"]
        ):
            return report
    if report.skipped or report.failed:
        if (
            report.when != "call"
            or not report.failed
            or call.excinfo is None
            or not _observed_failure(call.excinfo.value)
        ):
            _invalid = True
        else:
            _failed = True
    return report


@pytest.hookimpl(tryfirst=True)
def pytest_sessionfinish():
    global _finished
    _finished = time.monotonic()


def publish():
    # Publish evidence only after every plugin (including DB teardown) returned.
    if _started and _finished:
        Path(os.environ["MUTATION_REPORT"]).write_text(
            json.dumps(
                {
                    "python": float(os.environ["MUTATION_PYTHON"]),
                    "database_join": float(os.environ.get("MUTATION_DB_JOIN", "0")),
                    "database_prep": float(os.environ.get("MUTATION_DB_PREP", "0")),
                    "started": _started,
                    "finished": _finished,
                    "failed": _failed,
                    "invalid": _invalid,
                }
            )
        )
