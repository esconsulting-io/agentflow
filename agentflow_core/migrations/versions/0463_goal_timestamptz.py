"""Store the goal tables' timestamps as timestamptz (CQ-038, rulebook DATA-2).

The existing naive values are UTC wall-clock times. With the session time zone pinned to UTC, PostgreSQL converts
``timestamp`` to ``timestamptz`` (and back) as a binary-compatible change: the table is not rewritten and each value
keeps its instant, exactly as ``USING col AT TIME ZONE 'UTC'`` would, but without the rewrite that USING forces.
Indexes on a converted column are rebuilt under the ALTER's lock; goal tables hold one row per goal, criterion,
continuation and lifecycle event.

The previous release compares these columns with naive datetimes, so it cannot run against the new types.
"""

from alembic import op

revision = "0463_goal_timestamptz"
down_revision = "0468_paired_lifecycle_archived_at"
branch_labels = None
depends_on = None
backward_compatible = False

_COLUMNS: dict[str, tuple[str, ...]] = {
    "goal_runs": ("created_at", "updated_at", "deadline_at", "completed_at", "cancelled_at", "archived_at"),
    "goal_criteria": ("created_at", "updated_at"),
    "goal_events": ("created_at",),
    "goal_continuations": (
        "created_at",
        "updated_at",
        "expected_fire_at",
        "health_check_at",
        "completed_at",
        "cancelled_at",
        "failed_at",
    ),
}


def _retype(target: str) -> None:
    # A UTC session time zone makes timestamp <-> timestamptz binary-compatible (no table rewrite).
    op.execute("SELECT set_config('TimeZone', 'UTC', true)")
    for table, columns in _COLUMNS.items():
        changes = ", ".join(f"ALTER COLUMN {column} TYPE {target}" for column in columns)
        op.execute(f"ALTER TABLE {table} {changes}")


def upgrade() -> None:
    _retype("timestamptz")


def downgrade() -> None:
    _retype("timestamp")
