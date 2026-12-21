from pathlib import Path

from scripts import check_migration_lock as lock


def _tree(tmp_path: Path) -> Path:
    migrations = tmp_path / "migrations"
    (migrations / "versions").mkdir(parents=True)
    (migrations / "helper_v1.py").write_text("X = 1\n")
    (migrations / "transitive_v1.py").write_text("Y = 2\n")
    (migrations / "unused.py").write_text("Z = 3\n")
    (migrations / "helper_v1.py").write_text("from agentflow_core.migrations.transitive_v1 import Y\n")
    (migrations / "versions" / "0001_a.py").write_text("def upgrade():\n    from migrations import helper_v1\n")
    return migrations


def test_lock_covers_revisions_and_their_helper_closure(tmp_path: Path) -> None:
    migrations = _tree(tmp_path)

    names = sorted(lock.compute(migrations))

    assert names == [
        "migrations/helper_v1.py",
        "migrations/transitive_v1.py",
        "migrations/versions/0001_a.py",
    ]


def test_check_tree_reports_edits_deletions_and_unlocked_files(tmp_path: Path) -> None:
    migrations = _tree(tmp_path)
    locked = lock.compute(migrations)
    (migrations / "versions" / "0001_a.py").write_text("def upgrade():\n    pass\n")
    (migrations / "versions" / "0002_b.py").write_text("")

    problems = lock.check_tree(locked, lock.compute(migrations))

    assert "migrations/versions/0001_a.py: locked file changed" in problems
    assert "migrations/versions/0002_b.py: not in migrations/versions.lock" in problems
    # 0001 no longer imports the helpers, so they drop out of the computed set: reported as deleted.
    assert "migrations/helper_v1.py: locked file deleted" in problems


def test_history_changes_allow_appends_only() -> None:
    base = {"a": "1", "b": "2"}

    assert lock.history_changes(base, {"a": "1", "b": "2", "c": "3"}) == []
    assert lock.history_changes(base, {"a": "9", "c": "3"}) == ["a: hash changed", "b: removed from the lock"]


def test_lock_round_trips() -> None:
    entries = {"migrations/versions/0002_b.py": "bb", "migrations/versions/0001_a.py": "aa"}

    assert lock.parse_lock(lock.render_lock(entries)) == entries


def test_repository_lock_matches_tree() -> None:
    actual = lock.compute()
    current = lock.parse_lock(lock.LOCK_PATH.read_text(encoding="utf-8"))

    assert lock.check_tree(current, actual) == []
    assert lock.check_manifest_folded(actual) == []
