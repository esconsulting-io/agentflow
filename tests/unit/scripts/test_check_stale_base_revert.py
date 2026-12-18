"""scripts/check_stale_base_revert.py on tiny git repos built in tmp_path."""

from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from scripts.check_stale_base_revert import find_reverts

_SCOPE_LINES = [f"    line {i} of write_scope\n" for i in range(20)]
_BASE_DB = "def get_session():\n    return None\n"
_WRITE_SCOPE = _BASE_DB + "\n\ndef write_scope():\n" + "".join(_SCOPE_LINES)


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()


def _commit(repo: Path, message: str, files: dict[str, str]) -> str:
    for name, content in files.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    _commit(tmp_path, "base", {"db_session.py": _BASE_DB, "runs.py": "def stop():\n    pass\n"})
    return tmp_path


def test_catches_the_2993_shape(repo: Path) -> None:
    """#2972 adds write_scope; #2993, rebased onto it but committed from a stale tree, deletes it again."""
    write_scope = _commit(
        repo,
        "feat(database): write_scope (#2972)",
        {"db_session.py": _WRITE_SCOPE, "test_db_session_scopes.py": "".join(f"# test {i}\n" for i in range(30))},
    )
    _git(repo, "checkout", "-q", "-b", "pr")
    (repo / "test_db_session_scopes.py").unlink()
    _commit(
        repo,
        "fix(runs): a stop signal during settlement no longer leaves the run open",
        {"db_session.py": _BASE_DB, "runs.py": "def stop():\n    settle()\n"},
    )

    [revert] = find_reverts(repo, "main", "pr")

    assert revert.commit == write_scope
    assert revert.removed == revert.surviving == 53


def test_pr_rewriting_its_own_lines_passes(repo: Path) -> None:
    _commit(repo, "feat: write_scope", {"db_session.py": _WRITE_SCOPE})
    _git(repo, "checkout", "-q", "-b", "pr")
    _commit(repo, "add helper", {"helper.py": "".join(f"x{i} = {i}\n" for i in range(40))})
    _commit(repo, "rewrite helper", {"helper.py": "".join(f"y{i} = {i}\n" for i in range(10))})
    _commit(repo, "move helper", {"helpers/__init__.py": (repo / "helper.py").read_text()})
    (repo / "helper.py").unlink()
    _commit(repo, "drop old helper", {})

    assert find_reverts(repo, "main", "pr") == []


def test_recent_commit_with_a_binary_file_is_still_judged(repo: Path) -> None:
    # One line of bytes that are not UTF-8: git blame prints them verbatim.
    (repo / "logo.png").write_bytes(b"\x89PNG\xff\xfe\x00" * 8)
    feature = _commit(repo, "feat: write_scope with a logo", {"db_session.py": _WRITE_SCOPE})
    _git(repo, "checkout", "-q", "-b", "pr")
    _commit(repo, "drop write_scope", {"db_session.py": _BASE_DB})

    [revert] = find_reverts(repo, "main", "pr")

    assert (revert.commit, revert.removed) == (feature, 23)


def test_editing_part_of_a_recent_commit_passes(repo: Path) -> None:
    _commit(repo, "feat: write_scope", {"db_session.py": _WRITE_SCOPE})
    _git(repo, "checkout", "-q", "-b", "pr")
    edited = _WRITE_SCOPE.replace("line 3 of", "line three of").replace("line 4 of", "line four of")
    _commit(repo, "tweak write_scope", {"db_session.py": edited})

    assert find_reverts(repo, "main", "pr") == []


def test_stale_merge_base_that_never_touches_main_changes_passes(repo: Path) -> None:
    _git(repo, "checkout", "-q", "-b", "pr")
    _commit(repo, "fix runs", {"runs.py": "def stop():\n    settle()\n"})
    _git(repo, "checkout", "-q", "main")
    _commit(repo, "feat: write_scope", {"db_session.py": _WRITE_SCOPE})

    assert find_reverts(repo, "main", "pr") == []


def test_revert_ok_trailer_declares_the_revert(repo: Path) -> None:
    write_scope = _commit(repo, "feat: write_scope", {"db_session.py": _WRITE_SCOPE})
    _git(repo, "checkout", "-q", "-b", "pr")
    _commit(
        repo,
        f"revert write_scope\n\nRevert-ok: {write_scope[:10]} write_scope broke tenant sessions",
        {"db_session.py": _BASE_DB},
    )

    assert find_reverts(repo, "main", "pr") == []


def test_git_revert_is_recognised(repo: Path) -> None:
    write_scope = _commit(repo, "feat: write_scope", {"db_session.py": _WRITE_SCOPE})
    _git(repo, "checkout", "-q", "-b", "pr")
    _git(repo, "revert", "--no-edit", write_scope)

    assert find_reverts(repo, "main", "pr") == []


def test_trailer_without_reason_does_not_count(repo: Path) -> None:
    write_scope = _commit(repo, "feat: write_scope", {"db_session.py": _WRITE_SCOPE})
    _git(repo, "checkout", "-q", "-b", "pr")
    _commit(repo, f"oops\n\nRevert-ok: {write_scope[:10]}", {"db_session.py": _BASE_DB})

    assert [r.commit for r in find_reverts(repo, "main", "pr")] == [write_scope]
