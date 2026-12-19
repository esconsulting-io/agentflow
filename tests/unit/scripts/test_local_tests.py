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


@pytest.fixture
def published(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[dict[str, object]]:
    """What GitHub lists as test maps, newest first. The checkout contains the commits ``old`` and ``new``."""
    listed: list[dict[str, object]] = []

    def gh(_: str, path: str) -> bytes:
        if not path.endswith("/zip"):
            return json.dumps({"artifacts": listed}).encode()
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as content:
            content.writestr("test-map.sqlite", f"map {path.split('/')[-2]}")
        return archive.getvalue()

    monkeypatch.setattr(host, "CACHE", tmp_path)
    monkeypatch.setattr(host, "gh", gh)
    monkeypatch.setattr(host, "output", lambda *_: "new\nold\n")
    return listed


def artifact(
    identity: int, commit: str, *, branch: str = "main", head_repository: int = 1, expired: bool = False
) -> dict[str, object]:
    source = {"repository_id": 1, "head_repository_id": head_repository, "head_branch": branch, "head_sha": commit}
    return {"id": identity, "expired": expired, "workflow_run": source}


def test_only_a_map_made_on_this_repositorys_main_is_downloaded(
    tmp_path: Path, published: list[dict[str, object]]
) -> None:
    published += [
        artifact(5, "new", head_repository=2),
        artifact(4, "new", branch="feature"),
        artifact(3, "new", expired=True),
    ]
    with pytest.raises(host.MapUnavailable, match="main has not published one"):
        host.fitting_map()
    published.append(artifact(2, "old"))
    assert host.fitting_map(check_now=True) == (tmp_path / "test-map-2.sqlite", True)
    assert (tmp_path / "test-map-2.sqlite").read_text() == "map 2"


def test_github_is_asked_again_only_after_a_while_or_when_the_map_is_no_use(
    tmp_path: Path, published: list[dict[str, object]]
) -> None:
    published.append(artifact(1, "old"))
    assert host.fitting_map() == (tmp_path / "test-map-1.sqlite", True)
    published.insert(0, artifact(2, "new"))
    assert host.fitting_map() == (tmp_path / "test-map-1.sqlite", False)
    assert host.fitting_map(check_now=True) == (tmp_path / "test-map-2.sqlite", True)


def test_the_map_is_the_newest_one_of_a_commit_the_checkout_contains(
    tmp_path: Path, published: list[dict[str, object]], capsys: pytest.CaptureFixture[str]
) -> None:
    published += [artifact(4, "later"), artifact(3, "new"), artifact(2, "old")]
    assert host.fitting_map()[0] == tmp_path / "test-map-3.sqlite"
    assert "older than every test map" not in capsys.readouterr().out
    published[:] = [artifact(6, "latest"), artifact(5, "later")]
    assert host.fitting_map(check_now=True)[0] == tmp_path / "test-map-5.sqlite"
    assert "This branch is older than every test map" in capsys.readouterr().out


def test_without_github_the_map_at_hand_is_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, published: list[dict[str, object]]
) -> None:
    def fail(*_: str) -> bytes:
        raise host.MapUnavailable("GitHub did not answer within a minute")

    published.append(artifact(1, "old"))
    host.fitting_map()
    monkeypatch.setattr(host, "gh", fail)
    assert host.fitting_map(check_now=True) == (tmp_path / "test-map-1.sqlite", True)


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
