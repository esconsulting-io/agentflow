"""scripts/ci/history_guard.sh and scripts/git-hooks/pre-push on tiny git repos built in tmp_path.

Each repo mimics the real layout: a root, a prefix shared with the old history, the clean-lineage anchor and a clean
main. "Old" commits branch off the prefix without the anchor, as agentflow-legacy and PR #1's head do.
"""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import shutil
import subprocess

import pytest

REPO = Path(__file__).resolve().parents[3]
GUARD = REPO / "scripts" / "ci" / "history_guard.sh"
HOOK = REPO / "scripts" / "git-hooks" / "pre-push"
GITLEAKS = os.environ.get("GITLEAKS") or shutil.which("gitleaks")
needs_gitleaks = pytest.mark.skipif(GITLEAKS is None, reason="gitleaks is not installed (CI installs it)")

# Built at run time so this file holds no literal the repository's own secret scan would flag.
FAKE_AWS_KEY_ID = "AKIA" + "QX7RW3NB5TZV2KLM"


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


@dataclass
class Repo:
    path: Path
    guard_dir: Path
    root: str
    prefix: str
    main: str

    def commit(self, message: str, files: dict[str, str] | None = None, remove: tuple[str, ...] = ()) -> str:
        for name, content in (files or {}).items():
            (self.path / name).write_text(content)
            _git(self.path, "add", name)
        for name in remove:
            _git(self.path, "rm", "-q", name)
        _git(self.path, "commit", "-q", "--allow-empty", "-m", message)
        return _git(self.path, "rev-parse", "HEAD")

    def guard(self, base: str, head: str, **env: str) -> subprocess.CompletedProcess[str]:
        run_env = {**os.environ, "HISTORY_GUARD_DIR": str(self.guard_dir), **env}
        if GITLEAKS is None:
            run_env["HISTORY_GUARD_LOCAL"] = "1"
        else:
            run_env["GITLEAKS"] = GITLEAKS
        return subprocess.run(
            ["bash", str(GUARD), base, head], cwd=self.path, env=run_env, capture_output=True, text=True
        )


@pytest.fixture
def guard_repo(tmp_path: Path) -> Repo:
    path = tmp_path / "repo"
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    _git(path, "config", "user.email", "ada@example.com")
    _git(path, "config", "user.name", "Ada")
    _git(path, "config", "commit.gpgsign", "false")
    r = Repo(path, tmp_path / "guard", "", "", "")
    r.root = r.commit("root", {"README.md": "root\n"})
    r.prefix = r.commit("shared prefix", {"README.md": "prefix\n"})
    anchor = r.commit("first rewritten commit", {"README.md": "anchor\n"})
    r.main = r.commit("clean main", {"app.py": "print('main')\n"})
    r.guard_dir.mkdir()
    (r.guard_dir / "anchors.txt").write_text(f"root {r.root}\nanchor {anchor}\n")
    (r.guard_dir / "denied-commits.txt").write_text("# none\n")
    (r.guard_dir / "denied-blobs.txt").write_text("# none\n")
    return r


def _old_commit(repo: Repo) -> str:
    """A commit on the old lineage: it shares the prefix but not the anchor."""
    _git(repo.path, "checkout", "-q", "-b", "old", repo.prefix)
    old = repo.commit("old history", {"old.py": "print('old')\n"})
    _git(repo.path, "checkout", "-q", "main")
    return old


def test_a_clean_branch_passes(guard_repo: Repo) -> None:
    _git(guard_repo.path, "checkout", "-q", "-b", "feature")
    head = guard_repo.commit("feature", {"feature.py": "print('feature')\n"})
    result = guard_repo.guard(guard_repo.main, head)
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"1 commit(s) in {guard_repo.main}..{head}" in result.stdout


def test_a_branch_built_on_old_history_fails(guard_repo: Repo) -> None:
    old = _old_commit(guard_repo)
    result = guard_repo.guard(guard_repo.main, old)
    assert result.returncode == 1
    assert f"{old} does not descend from" in result.stdout


def test_an_old_commit_merged_into_a_clean_branch_fails_without_a_denylist_entry(guard_repo: Repo) -> None:
    old = _old_commit(guard_repo)
    _git(guard_repo.path, "checkout", "-q", "-b", "feature")
    _git(guard_repo.path, "merge", "-q", "--no-ff", "-m", "merge old", old)
    head = _git(guard_repo.path, "rev-parse", "HEAD")
    result = guard_repo.guard(guard_repo.main, head)
    assert result.returncode == 1
    assert "reaches 1 commit(s) that are not on the clean lineage" in result.stdout
    assert old in result.stdout


def test_a_denied_commit_is_named(guard_repo: Repo) -> None:
    old = _old_commit(guard_repo)
    (guard_repo.guard_dir / "denied-commits.txt").write_text(f"{old} legacy main\n")
    result = guard_repo.guard(guard_repo.main, old)
    assert result.returncode == 1
    assert f"reaches denied commit {old} (legacy main)" in result.stdout


def test_a_denied_blob_fails_even_on_a_clean_branch(guard_repo: Repo) -> None:
    content = "customer,email\nexample,a@example.com\n"
    blob = subprocess.run(
        ["git", "hash-object", "--stdin"],
        cwd=guard_repo.path,
        input=content,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    (guard_repo.guard_dir / "denied-blobs.txt").write_text(f"# removed content\n{blob}\n")
    _git(guard_repo.path, "checkout", "-q", "-b", "feature")
    head = guard_repo.commit("re-add removed content", {"contacts.csv": content})
    result = guard_repo.guard(guard_repo.main, head)
    assert result.returncode == 1
    assert f"denied blob {blob} is in {guard_repo.main}..{head}" in result.stdout


def test_a_range_over_the_commit_limit_fails(guard_repo: Repo) -> None:
    _git(guard_repo.path, "checkout", "-q", "-b", "feature")
    for n in range(3):
        head = guard_repo.commit(f"commit {n}")
    assert guard_repo.guard(guard_repo.main, head, HISTORY_GUARD_MAX_COMMITS="3").returncode == 0
    result = guard_repo.guard(guard_repo.main, head, HISTORY_GUARD_MAX_COMMITS="2")
    assert result.returncode == 1
    assert "has 3 commits (limit 2)" in result.stdout


@needs_gitleaks
def test_a_secret_added_and_deleted_within_the_range_fails(guard_repo: Repo) -> None:
    _git(guard_repo.path, "checkout", "-q", "-b", "feature")
    guard_repo.commit("add config", {"settings.py": f'AWS_ACCESS_KEY_ID = "{FAKE_AWS_KEY_ID}"\n'})
    head = guard_repo.commit("remove config", remove=("settings.py",))
    assert not (guard_repo.path / "settings.py").exists()
    result = guard_repo.guard(guard_repo.main, head)
    assert result.returncode == 1
    assert f"gitleaks found a secret in a commit in {guard_repo.main}..{head}" in result.stdout
    assert FAKE_AWS_KEY_ID not in result.stdout + result.stderr


@needs_gitleaks
def test_a_secret_added_while_resolving_a_merge_fails(guard_repo: Repo) -> None:
    _git(guard_repo.path, "checkout", "-q", "-b", "feature")
    guard_repo.commit("feature", {"feature.py": "print('feature')\n"})
    _git(guard_repo.path, "checkout", "-q", "main")
    guard_repo.commit("main moves on", {"other.py": "print('other')\n"})
    base = _git(guard_repo.path, "rev-parse", "HEAD")
    _git(guard_repo.path, "checkout", "-q", "feature")
    _git(guard_repo.path, "merge", "-q", "--no-ff", "--no-commit", "main")
    (guard_repo.path / "settings.py").write_text(f'AWS_ACCESS_KEY_ID = "{FAKE_AWS_KEY_ID}"\n')
    _git(guard_repo.path, "add", "settings.py")
    _git(guard_repo.path, "commit", "-q", "-m", "merge main")
    head = guard_repo.commit("remove config", remove=("settings.py",))
    result = guard_repo.guard(base, head)
    assert result.returncode == 1
    assert "gitleaks found a secret" in result.stdout


def _install_guard_on_main(repo: Repo) -> None:
    """Commit the guard and its lists to main, as on the real repository, so the hook can read them from origin/main."""
    (repo.path / "scripts" / "ci").mkdir(parents=True)
    shutil.copy(GUARD, repo.path / "scripts" / "ci" / "history_guard.sh")
    shutil.copytree(repo.guard_dir, repo.path / ".github" / "history-guard")
    (repo.path / ".gitleaks.toml").write_text("[extend]\nuseDefault = true\n")
    _git(repo.path, "add", "scripts", ".github", ".gitleaks.toml")
    repo.main = repo.commit("add the history guard")


def test_the_pre_push_hook_refuses_old_history_and_lets_clean_branches_through(
    guard_repo: Repo, tmp_path: Path
) -> None:
    old = _old_commit(guard_repo)
    _install_guard_on_main(guard_repo)
    remote = tmp_path / "remote.git"
    _git(tmp_path, "init", "-q", "--bare", str(remote))
    _git(guard_repo.path, "remote", "add", "origin", str(remote))
    _git(guard_repo.path, "push", "-q", "origin", "main")
    _git(guard_repo.path, "fetch", "-q", "origin")
    hooks = Path(_git(guard_repo.path, "rev-parse", "--path-format=absolute", "--git-common-dir")) / "hooks"
    shutil.copy(HOOK, hooks / "pre-push")
    _git(guard_repo.path, "checkout", "-q", "-b", "feature")
    guard_repo.commit("feature", {"feature.py": "print('feature')\n"})
    # A worktree with the old branch checked out has no copy of the guard; the shared hook still checks it.
    _git(guard_repo.path, "worktree", "add", "-q", str(tmp_path / "old-wt"), "old")

    clean = subprocess.run(
        ["git", "push", "-q", "origin", "feature"], cwd=guard_repo.path, capture_output=True, text=True
    )
    refused = subprocess.run(["git", "push", "origin", "old"], cwd=tmp_path / "old-wt", capture_output=True, text=True)

    assert clean.returncode == 0, clean.stderr
    assert refused.returncode != 0
    assert "history guard: refusing to push refs/heads/old to refs/heads/old." in refused.stderr
    assert _git(remote, "for-each-ref", "--format=%(refname)") == "refs/heads/feature\nrefs/heads/main"
    assert old not in _git(remote, "rev-list", "--all")
