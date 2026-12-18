"""Operator-visible preflight results on two diverged local branches."""

from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys

import pytest

RUNNER = Path(__file__).resolve().parents[3] / "scripts/preflight.py"


def git(repo: Path, *args: str) -> str:
    return subprocess.check_output(["git", *args], cwd=repo, text=True).strip()


@pytest.fixture
def diverged_repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.name", "Example")
    git(tmp_path, "config", "user.email", "example@localhost")
    (tmp_path / ".gitignore").write_text(".preflight/\n")
    (tmp_path / "uv.lock").write_text("old")
    (tmp_path / "ci").mkdir()
    (tmp_path / "ci/checks.toml").write_text(
        """version = 1
setup = []
[scope]
[[checks]]
name = "lock"
scope = "always"
command = "cat uv.lock feature"
"""
    )
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "Base")
    git(tmp_path, "branch", "pr")
    (tmp_path / "uv.lock").write_text("new")
    git(tmp_path, "commit", "-qam", "Advance main")
    git(tmp_path, "update-ref", "refs/remotes/origin/main", "HEAD")
    git(tmp_path, "switch", "-q", "pr")
    (tmp_path / "feature").write_text("feature")
    git(tmp_path, "add", ".")
    git(tmp_path, "commit", "-qm", "Change on PR")
    return tmp_path


def run(diverged_repo: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run([sys.executable, str(RUNNER), "--full"], cwd=diverged_repo, capture_output=True, text=True)


def test_result_describes_the_files_actually_executed_on_the_merge(diverged_repo):
    process = run(diverged_repo)
    assert process.returncode == 0, process.stderr
    result = json.loads((diverged_repo / ".preflight/result.json").read_text())
    assert result["passed"] is True
    assert result["merged_tree"] == git(diverged_repo, "merge-tree", "--write-tree", "origin/main", "HEAD")
    assert result["head_tree"] == git(diverged_repo, "rev-parse", "HEAD^{tree}")
    assert result["uv_lock_sha256"] == sha256(b"new").hexdigest()
    assert result["manifest_sha256"] == sha256((diverged_repo / "ci/checks.toml").read_bytes()).hexdigest()
    assert result["checks"][0]["log_sha256"] == sha256(b"newfeature").hexdigest()
    assert (diverged_repo / "uv.lock").read_text() == "old"


def test_dirty_tree_invalidates_previous_success(diverged_repo):
    path = diverged_repo / ".preflight/result.json"
    path.parent.mkdir()
    path.write_text('{"passed":true}')
    (diverged_repo / "untracked").touch()
    process = run(diverged_repo)
    assert process.returncode == 1
    assert "Uncommitted changes" in process.stderr
    assert not path.exists()


def test_merge_conflict_produces_no_result(diverged_repo):
    (diverged_repo / "uv.lock").write_text("conflict")
    git(diverged_repo, "commit", "-qam", "Conflicting update")
    process = run(diverged_repo)
    assert process.returncode == 1
    assert "Update the branch" in process.stderr
    assert not (diverged_repo / ".preflight/result.json").exists()


def test_failed_command_is_reported_and_later_checks_still_run(diverged_repo):
    path = diverged_repo / "ci/checks.toml"
    path.write_text(
        path.read_text().replace("cat uv.lock feature", "exit 7")
        + '\n[[checks]]\nname = "migration-lock"\nscope = "always"\ncommand = "true"\n'
    )
    git(diverged_repo, "commit", "-qam", "A failing check")
    process = run(diverged_repo)
    assert process.returncode == 1
    assert "Failed checks: lock" in process.stderr
    result = json.loads((diverged_repo / ".preflight/result.json").read_text())
    assert result["passed"] is False
    assert [(r["name"], r["exit_code"]) for r in result["checks"]] == [("lock", 7), ("migration-lock", 0)]


def test_profile_records_cleanup_outside_result_without_copying_secrets(diverged_repo, monkeypatch):
    monkeypatch.setenv("PREFLIGHT_PROFILE", "1")
    monkeypatch.setenv("API_TOKEN", "private-test-value")
    assert run(diverged_repo).returncode == 0
    folder = diverged_repo / ".preflight"
    trace = (folder / "spans.jsonl").read_text()
    assert "private-test-value" not in trace
    rows = [json.loads(line) for line in trace.splitlines()]
    assert [(row["phase"], row["name"]) for row in rows] == [
        ("checkout", ""),
        ("selection", ""),
        ("check", "lock"),
        ("teardown", "services"),
        ("publication", ""),
        ("teardown", "checkout"),
    ]
    times = [row[key] for row in rows for key in ("start", "end")]
    assert times == sorted(times)
    result = json.loads((folder / "result.json").read_text())
    assert result["version"] == 1
    assert set(result["checks"][0]) == {"name", "command", "exit_code", "duration_seconds", "log_sha256"}


def test_benchmark_excludes_provisioning_and_preserves_overlapping_wall_time(tmp_path):
    from scripts.benchmark_preflight import summarize

    spans = [
        {"phase": "setup", "check": "migrate", "name": "linux", "start": 1, "end": 5},
        {"phase": "check", "name": "migrate", "start": 1, "end": 8},
        {"phase": "check", "name": "unit", "start": 6, "end": 10},
    ]
    (tmp_path / "spans.jsonl").write_text("\n".join(map(json.dumps, spans)))
    record = {"seconds": 11}
    summarize(tmp_path, record)
    assert record["seconds"] == 11
    assert [row["execution"] for row in record["spans"] if row["phase"] == "check"] == [3, 4]


def test_profile_counts_worker_phases_once_and_excludes_case_values(tmp_path, monkeypatch):
    from scripts.benchmark_preflight import summarize

    (tmp_path / "profiles").mkdir()
    (tmp_path / "test_sample.py").write_text("""
import pytest

@pytest.fixture
def owned_data():
    return 1

@pytest.mark.parametrize("value", [1, 2], ids=["private-one", "private-two"])
def test_case(owned_data, value):
    assert value >= owned_data
""")
    monkeypatch.setenv("PREFLIGHT_PROFILES", str(tmp_path / "profiles"))
    monkeypatch.setenv("PYTHONPATH", str(RUNNER.parent))
    subprocess.run(
        [sys.executable, "-m", "pytest", "-n", "2", "-p", "preflight_pytest", "-q"], cwd=tmp_path, check=True
    )
    files = list((tmp_path / "profiles").glob("*.json"))
    assert len(files) == 2
    run = {}
    summarize(tmp_path, run)
    profile = run["pytest"]
    assert set(profile["phases"]) == {"call", "setup", "teardown"}
    assert profile["modules"] == {"test_sample.py": pytest.approx(sum(profile["phases"].values()))}
    assert "owned_data" in profile["fixtures"]
    assert "private-" not in json.dumps(run)
