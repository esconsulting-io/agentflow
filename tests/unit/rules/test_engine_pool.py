"""The engine's parallel file check never forks the calling process.

Forking a pytest process that ddtrace (or any plugin) has filled with threads hung ``pytest tests/unit/rules`` on
macOS for hours: ``fork()`` blocked in ddtrace's native at-fork handler. Workers are spawned instead.
"""

from __future__ import annotations

import os
from pathlib import Path, PurePosixPath
import subprocess
import threading

import pytest

from rules import neut_1_customer_names as customer_names
from rules.engine import core, docs
from rules.engine.api import Finding
from rules.engine.repo import ROOT, Repo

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


@pytest.fixture
def example_checkout(tmp_path: Path) -> Path:
    """Enough files to reach the pool: every rule's own examples, and a customer name for the whole-repo rule."""
    files: dict[str, str] = {}
    for rule in CHECKED:
        for fixture in docs.fixtures(ROOT, rule):
            path = PurePosixPath(fixture.path)
            if fixture.path in files:  # another rule's example has this path
                path = path.with_stem(f"{path.stem}_{len(files)}")
            files[str(path)] = fixture.text
    files[customer_names.DENYLIST] = f"{customer_names.name_hash('acmecorp')} {len('acmecorp')}\n"
    files["agentflow_core/config/customer.py"] = 'NAME = "acmecorp"\n'
    files |= {f"agentflow_core/padding/module_{index}.py": "VALUE = 1\n" for index in range(200)}
    for path, text in files.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text, encoding="utf-8")
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    subprocess.run(["git", "-C", str(tmp_path), "add", "-A"], check=True)
    return tmp_path


def test_a_large_check_runs_in_spawned_workers_with_the_serial_results(
    monkeypatch: pytest.MonkeyPatch, example_checkout: Path
) -> None:
    repo = Repo(example_checkout)
    paths = repo.expand(["."])
    pools: list[int] = []
    make_context = core.pool_context
    monkeypatch.setattr(core, "pool_context", lambda: pools.append(1) or make_context())

    _FORKS.clear()
    _watching.set()
    try:
        pooled = _collect_with_deadline(repo, paths)
    finally:
        _watching.clear()
    assert pools == [1], "too few files to reach the pool path"
    assert _FORKS == [], "the rules engine forked the test process"

    monkeypatch.setattr(os, "cpu_count", lambda: 1)  # one worker: the in-process path
    serial = _collect_with_deadline(Repo(example_checkout), paths)
    assert pools == [1]
    assert sorted(pooled, key=repr) == sorted(serial, key=repr)
    # An example marks a violation of every rule except those that measure something.
    assert {rule.id for rule in CHECKED if rule.metric is None} <= {finding.rule for finding in pooled}
