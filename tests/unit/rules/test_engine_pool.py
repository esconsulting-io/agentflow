"""The engine's parallel file check never forks the calling process.

Forking a pytest process that ddtrace (or any plugin) has filled with threads hung ``pytest tests/unit/rules`` on
macOS for hours: ``fork()`` blocked in ddtrace's native at-fork handler. Workers are spawned instead.
"""

from __future__ import annotations

import os
import threading

import pytest

from rules.engine import core
from rules.engine.api import Finding
from rules.engine.repo import Repo

# Every per-file rule, and one whole-repo rule that has findings to carry back from a worker.
WHOLE_REPO = "NEUT-1/customer-names"
CHECKED = [rule for rule in core.load_rules().values() if rule.per_file or rule.id == WHOLE_REPO]
_FORKS: list[int] = []
_watching = threading.Event()


def _record_fork() -> None:
    if _watching.is_set():
        _FORKS.append(os.getpid())


os.register_at_fork(before=_record_fork)


def _collect_with_deadline(repo: Repo, paths: set[str], seconds: float = 300) -> list[Finding]:
    """``core.collect`` on a daemon thread, so a hung pool fails the test instead of hanging the run."""
    result: list[list[Finding]] = []
    worker = threading.Thread(target=lambda: result.append(core.collect(repo, CHECKED, paths)), daemon=True)
    worker.start()
    worker.join(seconds)
    assert result, f"the rules engine did not finish within {seconds}s (a forked pool deadlocks)"
    return result[0]


def test_pool_workers_are_spawned_not_forked() -> None:
    assert core.pool_context().get_start_method() == "spawn"


def test_a_large_check_runs_in_spawned_workers_with_the_serial_results(monkeypatch: pytest.MonkeyPatch) -> None:
    repo = Repo()
    paths = repo.expand(["migrations", "scripts/release"])
    assert len(paths) >= 200, "too few files to reach the pool path"

    _FORKS.clear()
    _watching.set()
    try:
        pooled = _collect_with_deadline(repo, paths)
    finally:
        _watching.clear()
    assert _FORKS == [], "the rules engine forked the test process"

    monkeypatch.setattr(os, "cpu_count", lambda: 1)  # one worker: the in-process path
    assert any(finding.rule == WHOLE_REPO for finding in pooled)
    assert sorted(pooled, key=repr) == sorted(_collect_with_deadline(Repo(), paths), key=repr)
