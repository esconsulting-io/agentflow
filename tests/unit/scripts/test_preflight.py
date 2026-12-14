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
