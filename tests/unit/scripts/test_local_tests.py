"""Decisions ``make test-changed`` makes before it starts pytest (``scripts/local_tests/run.py``)."""

from __future__ import annotations

import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import zipfile

import pytest

from scripts.local_tests import host, kept_databases, run


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    root = tmp_path / "checkout"
    for name in ("migrate.py", "lazy.py", "catalog/agent.md", "local/agent.md", "unrelated.py"):
        (root / name).parent.mkdir(parents=True, exist_ok=True)
        (root / name).write_text("")
    # What the two builds do: the first imports a module inside a function, the second lists and reads a directory,
    (root / "migrate.py").write_text("def plan():\n    import lazy\nplan()\n")
    # and then looks for a file that is not there.
    (root / "sync.py").write_text(
        "import os\nfor name in os.listdir('catalog'):\n    open('catalog/' + name).read()\n"
        "try:\n    open('local/override.md')\nexcept FileNotFoundError:\n    pass\n"
    )
    (root / ".gitignore").write_text("__pycache__/\n")
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    stage(root)
    return root


def stage(root: Path) -> None:
    subprocess.run(["git", "-C", str(root), "add", "-A"], check=True)


def build(root: Path, script: str, records: Path) -> None:
    recorder = Path(kept_databases.__file__).parent / "recorded_inputs"
    environment = {**os.environ, "PYTHONPATH": str(recorder), "AGENTFLOW_TEST_BUILD_INPUTS": str(records)}
    subprocess.run([sys.executable, script], cwd=root, env=environment, check=True)


@pytest.mark.parametrize(
    ("edited", "reused"),
    [
        ("migrate.py", (False, False)),
        ("lazy.py", (False, False)),
        ("catalog/agent.md", (True, False)),
        ("catalog/new.md", (True, False)),
        ("local/override.md", (True, False)),
        ("unrelated.py", (True, True)),
    ],
)
def test_kept_databases_are_reused_until_something_they_were_built_from_changes(
    checkout: Path, tmp_path: Path, edited: str, reused: tuple[bool, bool]
) -> None:
    names = kept_databases.choose(tmp_path, set(), checkout)
    build(checkout, "migrate.py", tmp_path / "records/template")
    build(checkout, "sync.py", tmp_path / "records/source")
    kept_databases.remember(tmp_path, names, tmp_path / "records", set(names), checkout)
    (checkout / edited).write_text("# edited\n")
    stage(checkout)
    chosen = kept_databases.choose(tmp_path, set(names), checkout)
    assert (chosen[0] == names[0], chosen[1] == names[1]) == reused


def test_a_database_whose_build_was_interrupted_is_not_reused(checkout: Path, tmp_path: Path) -> None:
    names = kept_databases.choose(tmp_path, set(), checkout)
    # The template exists, but the run ended before it could describe it. The source was never finished.
    assert kept_databases.described(tmp_path) == set()
    build(checkout, "migrate.py", tmp_path / "records/template")
    kept_databases.remember(tmp_path, names, tmp_path / "records", {names[0]}, checkout)
    assert kept_databases.described(tmp_path) == {names[0]}


def test_a_database_whose_build_left_no_record_is_not_reused(checkout: Path, tmp_path: Path) -> None:
    names = kept_databases.choose(tmp_path, set(), checkout)
    build(checkout, "migrate.py", tmp_path / "records/template")
    kept_databases.remember(tmp_path, names, tmp_path / "records", set(names), checkout)
    assert kept_databases.described(tmp_path) == {names[0]}


@pytest.mark.parametrize(
    ("total", "seconds", "workers"),
    [
        (8, [400.0, 100.0], [6, 2]),
        (8, [1000.0, 0.5], [7, 1]),
        (8, [3.0], [1]),
        (8, [12.0, 0.0], [3, 1]),
        (1, [400.0, 100.0], [1, 1]),
    ],
)
def test_workers_follow_expected_time_and_none_starts_without_work(
    total: int, seconds: list[float], workers: list[int]
) -> None:
    assert run.split_workers(total, seconds) == workers


@pytest.mark.parametrize(("asked", "exit_code"), [(True, 5), (False, 0)])
def test_a_request_that_matches_no_test_fails(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], asked: bool, exit_code: int
) -> None:
    # pytest exits with 5 when it collects nothing, or deselects everything.
    session = run.Session("unit", ["tests/unit/test_a.py"], 1, tmp_path, exit_code=5)
    assert run.Report([session], started=0.0).finish(asked=asked) == exit_code
    assert ("No test matches what you asked for" in capsys.readouterr().out) is asked


def test_a_session_that_broke_off_is_reported_beside_failures_of_another(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    database = run.Session("database", [], 1, tmp_path, exit_code=1, collected=1, outcomes={"a": "failed"})
    unit = run.Session("unit", [], 1, tmp_path, exit_code=3, collected=10, outcomes={"b": "passed"})
    database.log.write_text("")
    unit.log.write_text("INTERNALERROR> AssertionError")
    report = run.Report([database, unit], started=0.0)
    report.failures.append("a")
    assert report.finish(asked=False) == 1
    printed = capsys.readouterr().out
    assert "The unit session stopped early with exit code 3" in printed
    assert "9 of its 10 tests did not run" in printed
    assert "INTERNALERROR> AssertionError" in printed
    assert "The database session stopped" not in printed


def test_without_a_map_the_run_says_so_and_selects_by_imports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENTFLOW_TEST_DURATIONS", "")  # main() sets it; this restores it afterwards
    (tmp_path / "change.json").write_text('{"README.md": "before"}')
    arguments = ["--change", str(tmp_path / "change.json"), "--no-map", "main has not published one"]
    monkeypatch.setattr("sys.argv", ["run.py", *arguments, "--workers", "1", "--state", str(tmp_path)])
    monkeypatch.setattr(run, "affected_modules", lambda *_: [])
    assert run.main() == 0
    printed = capsys.readouterr().out
    assert "Not using the test map: main has not published one." in printed
    assert "Nothing to run: no test is known to use the changed files." in printed


def test_only_a_map_made_on_this_repositorys_main_is_downloaded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def artifact(identity: int, branch: str, head_repository: int, *, expired: bool = False) -> dict[str, object]:
        source = {"repository_id": 1, "head_repository_id": head_repository, "head_branch": branch}
        return {"id": identity, "expired": expired, "workflow_run": source}

    listed = [artifact(5, "main", 2), artifact(4, "feature", 1), artifact(3, "main", 1, expired=True)]
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as content:
        content.writestr("test-map.sqlite", "the map")

    def gh(_: str, path: str) -> bytes:
        return archive.getvalue() if path.endswith(("/2/zip", "/6/zip")) else json.dumps({"artifacts": listed}).encode()

    monkeypatch.setattr(host, "CACHE", tmp_path)
    monkeypatch.setattr(host, "gh", gh)
    with pytest.raises(host.MapUnavailable, match="main has not published one"):
        host.newest_map()
    listed.append(artifact(2, "main", 1))
    assert host.newest_map() == (tmp_path / "test-map-2.sqlite", True)
    assert (tmp_path / "test-map-2.sqlite").read_text() == "the map"
    # GitHub is not asked again for a while, unless the map turned out to be no use.
    listed.insert(0, artifact(6, "main", 1))
    assert host.newest_map() == (tmp_path / "test-map-2.sqlite", False)
    assert host.newest_map(check_now=True) == (tmp_path / "test-map-6.sqlite", True)


def test_a_map_that_is_no_use_stops_the_run_only_while_a_newer_one_may_exist(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("AGENTFLOW_TEST_DURATIONS", "")  # main() sets it; this restores it afterwards
    (tmp_path / "change.json").write_text('{"README.md": "before"}')
    with contextlib.closing(sqlite3.connect(tmp_path / "map.sqlite")) as database:
        database.execute("PRAGMA user_version = 99")
    arguments = ["--change", str(tmp_path / "change.json"), "--map", str(tmp_path / "map.sqlite")]
    arguments = ["run.py", *arguments, "--workers", "1", "--state", str(tmp_path)]
    monkeypatch.setattr(run, "affected_modules", lambda *_: [])
    monkeypatch.setattr("sys.argv", [*arguments, "--map-unchecked"])
    assert run.main() == host.MAP_REFUSED
    assert "no use: it was made for another version of this command." in capsys.readouterr().out
    monkeypatch.setattr("sys.argv", arguments)
    assert run.main() == 0
    assert "Not using the test map: it was made for another version of this command." in capsys.readouterr().out


@pytest.mark.parametrize(
    ("docker_cpus", "gib", "busy", "workers", "reason"),
    [
        (12, 64.0, 0.0, 12, "12 fast cores"),
        (12, 64.0, 5.2, 7, "5 of 12 cores are busy"),
        (12, 64.0, 12.0, 3, "12 of 12 cores are busy"),
        (12, 10.0, 0.0, 4, "10 GiB of memory is free"),
        # Docker has only some of the machine's cores, and other programs fit on the rest.
        (8, 64.0, 4.0, 8, "8 fast cores"),
        (1, 4.0, 0.0, 1, "4 GiB of memory is free"),
    ],
)
def test_workers_leave_room_for_what_else_the_machine_is_doing(
    monkeypatch: pytest.MonkeyPatch, docker_cpus: int, gib: float, busy: float, workers: int, reason: str
) -> None:
    monkeypatch.delenv("TEST_WORKERS", raising=False)
    monkeypatch.setattr(host, "fast_cores", lambda available: available)
    assert host.worker_count(docker_cpus, gib, 12, busy) == (workers, reason)


@pytest.mark.parametrize(
    ("samples", "busy"), [([(100, 1000), (175, 1100)], 9.0), ([(100, 1000), (5, 40)], 0.0), ([None, None], 0.0)]
)
def test_busy_cores_come_from_the_work_done_between_two_samples(
    monkeypatch: pytest.MonkeyPatch, samples: list[tuple[int, int] | None], busy: float
) -> None:
    taken = iter(samples)
    monkeypatch.setattr(host, "cpu_ticks", lambda: next(taken))
    monkeypatch.setattr(host, "LOAD_SAMPLE_SECONDS", 0)
    monkeypatch.setattr(host.os, "cpu_count", lambda: 12)
    assert host.busy_cores() == busy
