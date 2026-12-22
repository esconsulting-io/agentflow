"""scripts/check_dco.py on tiny git repos built in tmp_path."""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from scripts.check_dco import main, unsigned_commits


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, message: str, *flags: str) -> str:
    _git(repo, "commit", "-q", "--allow-empty", "-m", message, *flags)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def dco_repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "Ada@example.com")
    _git(tmp_path, "config", "user.name", "Ada")
    _commit(tmp_path, "unsigned commit already on main")
    _git(tmp_path, "checkout", "-q", "-b", "pr")
    return tmp_path


def test_accepts_signed_commits_and_ignores_the_base(dco_repo: Path) -> None:
    _commit(dco_repo, "one", "-s")
    _commit(dco_repo, "two\n\nBody.\n\nSigned-off-by: Ada <ada@EXAMPLE.com>\nFixes: #1")
    assert unsigned_commits(dco_repo, "main", "pr") == []


def test_reports_each_commit_its_author_did_not_sign(dco_repo: Path) -> None:
    unsigned = _commit(dco_repo, "no sign-off")
    _commit(dco_repo, "signed", "-s")
    other = _commit(dco_repo, "someone else signed\n\nSigned-off-by: Bob <bob@example.com>")
    prose = _commit(dco_repo, "mentioned in prose\n\nSigned-off-by: Ada <ada@example.com> is missing here.\n\nThe end.")
    assert [line.split()[0] for line in unsigned_commits(dco_repo, "main", "pr")] == [
        commit[:10] for commit in (unsigned, other, prose)
    ]


def test_merge_commits_need_no_sign_off(dco_repo: Path) -> None:
    _commit(dco_repo, "signed", "-s")
    _git(dco_repo, "checkout", "-q", "main")
    _commit(dco_repo, "main moves on")
    _git(dco_repo, "checkout", "-q", "pr")
    _git(dco_repo, "merge", "-q", "--no-ff", "-m", "Merge main", "main")
    assert unsigned_commits(dco_repo, "main", "pr") == []


def test_the_suggested_command_fixes_a_failing_branch(
    dco_repo: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(dco_repo)
    _commit(dco_repo, "no sign-off")
    assert main(["--base", "main", "--head", "pr"]) == 1
    assert "git rebase --signoff" in capsys.readouterr().out
    _git(dco_repo, "rebase", "-q", "--signoff", "main")
    assert main(["--base", "main", "--head", "pr"]) == 0
