"""Decisions ``make test-changed`` makes before it starts pytest (``scripts/local_tests/run.py``)."""

from __future__ import annotations

import io
import json
from pathlib import Path
import subprocess
import zipfile

import pytest

from scripts.local_tests import host, run


@pytest.fixture
def checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    files = {
        "alembic.ini": "",
        "uv.lock": "",
        "scripts/db_migrate.py": "import framework.migrate\n",
        "migrations/env.py": "",
        "migrations/versions/0001.py": "from framework import models\n",
        "framework/__init__.py": "",
        "framework/migrate.py": "def plan():\n    import framework.lazy\n",
        "framework/models.py": "",
        "framework/lazy.py": "",
        "framework/prompts/system.md": "",
        "tests/unit/test_a.py": "",
    }
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    subprocess.run(["git", "init", "-q", str(tmp_path)], check=True)
    monkeypatch.setattr(run, "ROOT", tmp_path)
    return tmp_path


@pytest.mark.parametrize(
    ("edited", "template_changes", "source_changes"),
    [
        ("migrations/versions/0001.py", True, True),
        ("framework/models.py", True, True),
        ("framework/lazy.py", False, True),
        ("framework/prompts/system.md", False, True),
        ("tests/unit/test_a.py", False, False),
    ],
)
def test_kept_databases_are_rebuilt_when_what_built_them_changes(
    checkout: Path, edited: str, template_changes: bool, source_changes: bool
) -> None:
    template, source = run.database_names()
    with (checkout / edited).open("a") as stream:
        stream.write("\n# edited\n")
    new_template, new_source = run.database_names()
    assert (new_template != template, new_source != source) == (template_changes, source_changes)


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
        return archive.getvalue() if path.endswith("/2/zip") else json.dumps({"artifacts": listed}).encode()

    monkeypatch.setattr(host, "CACHE", tmp_path)
    monkeypatch.setattr(host, "gh", gh)
    with pytest.raises(host.MapUnavailable, match="main has not published one"):
        host.newest_map()
    listed.append(artifact(2, "main", 1))
    assert host.newest_map() == tmp_path / "test-map-2.sqlite"
    assert (tmp_path / "test-map-2.sqlite").read_text() == "the map"
