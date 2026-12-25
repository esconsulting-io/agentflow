"""Table lifecycle gate (rulebook DATA-7): coverage, cascades, retention jobs, the shrink-only debt list, the doc."""

from __future__ import annotations

from pathlib import Path

import sqlalchemy as sa

from agentflow_core.database.table_lifecycle import Bounded, Cascade, Keep, Retention, Unbounded
from scripts import check_table_lifecycle


def _metadata() -> sa.MetaData:
    metadata = sa.MetaData()
    sa.Table("conversations", metadata, sa.Column("id", sa.String, primary_key=True))
    sa.Table(
        "parts",
        metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("conversation_id", sa.String, sa.ForeignKey("conversations.id", ondelete="CASCADE")),
    )
    sa.Table(
        "notes",
        metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("conversation_id", sa.String, sa.ForeignKey("conversations.id")),
    )
    sa.Table(
        "snapshots",
        metadata,
        sa.Column("id", sa.String, primary_key=True),
        sa.Column("created_at", sa.DateTime(timezone=True)),
    )
    sa.Table("ticks", metadata, sa.Column("id", sa.String, primary_key=True))
    return metadata


GOOD = {
    "conversations": Keep(reason="user content"),
    "parts": Cascade(parent="conversations"),
    "notes": Bounded(by="one per conversation"),
    "snapshots": Retention(clock="created_at", window="30 days", job_type="snapshot_reaper"),
    "ticks": Unbounded(growth="one row per tick", follow_up="reap after 30 days"),
}


def _problems(entries: dict, *, baseline: frozenset[str] = frozenset({"ticks"})) -> list[str]:
    return check_table_lifecycle.problems(_metadata(), entries, frozenset({"snapshot_reaper"}), baseline)


def test_a_complete_registry_passes() -> None:
    assert _problems(GOOD) == []


def test_a_missing_or_stale_entry_fails() -> None:
    entries = {**{k: v for k, v in GOOD.items() if k != "notes"}, "gone": Keep(reason="x")}
    assert _problems(entries) == ["notes: no lifecycle entry", "gone: entry for a table that does not exist"]


def test_a_cascade_needs_a_real_on_delete_cascade_key() -> None:
    entries = {**GOOD, "notes": Cascade(parent="conversations")}
    assert _problems(entries) == ["notes: Cascade('conversations') but no ON DELETE CASCADE foreign key to it"]


def test_a_cascade_parent_needs_its_own_entry() -> None:
    entries = {k: v for k, v in GOOD.items() if k != "conversations"}
    assert "parts: cascades from 'conversations', which has no lifecycle entry" in _problems(entries)


def test_retention_needs_a_registered_job_and_a_real_clock() -> None:
    entries = {**GOOD, "snapshots": Retention(clock="updated_at", window="1 day", job_type="nope")}
    assert _problems(entries) == [
        "snapshots: Retention job type 'nope' is not registered",
        "snapshots: Retention clock 'updated_at' is not a column",
    ]


def test_new_unbounded_debt_fails() -> None:
    assert _problems(GOOD, baseline=frozenset()) == ["ticks: new Unbounded table; ship its reaper (Retention) instead"]


def test_registered_job_types_follow_literals_and_imported_constants(tmp_path: Path) -> None:
    package = tmp_path / "agentflow_core"
    package.mkdir()
    (package / "jobs.py").write_text('JOB_TYPE = "imported_job"\n', encoding="utf-8")
    (package / "handlers.py").write_text(
        "from agentflow_core.jobs import JOB_TYPE as OTHER_JOB_TYPE\n"
        'LOCAL_JOB_TYPE = "local_job"\n'
        'register_job_handler("literal_job", handler)\n'
        "register_job_handler(OTHER_JOB_TYPE, handler)\n"
        "register_job_handler(LOCAL_JOB_TYPE, handler)\n"
        "register_job_handler(unknown, handler)\n",
        encoding="utf-8",
    )
    assert check_table_lifecycle.registered_job_types(tmp_path) == {"literal_job", "imported_job", "local_job"}


def test_the_doc_lists_every_table_with_its_kind() -> None:
    doc = check_table_lifecycle.render_doc(GOOD)
    assert "| `parts` | cascade | Deleted with its `conversations` row. |" in doc
    assert "| `snapshots` | retention | The `snapshot_reaper` job deletes rows by `created_at` after 30 days. |" in doc
    assert "Totals: bounded 1, cascade 1, kept 1, retention 1, unbounded 1." in doc


def test_the_real_registry_matches_the_real_schema() -> None:
    assert check_table_lifecycle.main([]) == 0


def test_retention_by_a_worker_loop_needs_that_function() -> None:
    real = Retention(
        clock="created_at", window="1 hour", loop="agentflow_core/app/lifespan.py:_run_expired_cache_cleanup"
    )
    gone = Retention(clock="created_at", window="1 hour", loop="agentflow_core/app/lifespan.py:_no_such_loop")
    both = Retention(
        clock="created_at", window="1 hour", job_type="snapshot_reaper", loop="agentflow_core/app/lifespan.py:x"
    )
    assert _problems({**GOOD, "snapshots": real}) == []
    assert _problems({**GOOD, "snapshots": gone}) == [
        "snapshots: Retention loop 'agentflow_core/app/lifespan.py:_no_such_loop' is not a function in that file"
    ]
    assert _problems({**GOOD, "snapshots": both}) == ["snapshots: Retention names exactly one of job_type or loop"]


def test_a_retention_clock_may_live_on_the_table_that_references_the_rows() -> None:
    swept = Retention(clock="snapshots.created_at", window="30 days", job_type="snapshot_reaper")
    assert _problems({**GOOD, "ticks": swept}, baseline=frozenset()) == []
