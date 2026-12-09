"""Store the conversation tables' timestamps as timestamptz (CQ-038, rulebook DATA-2).

The existing naive values are UTC wall-clock times. With the session time zone pinned to UTC, PostgreSQL converts
``timestamp`` to ``timestamptz`` (and back) as a binary-compatible change: the table is not rewritten and each value
keeps its instant, exactly as ``USING col AT TIME ZONE 'UTC'`` would, but without the rewrite that USING forces.
Indexes on a converted column are rebuilt under the ALTER's lock; on ``conversations`` and ``conversation_parts`` that
takes time proportional to the table size.

Two columns defaulted to the naive ``clock_timestamp() AT TIME ZONE 'UTC'``; as timestamptz they default to
``clock_timestamp()`` (the same instant).

The previous release compares these columns with naive datetimes, so it cannot run against the new types.
"""

from alembic import op

revision = "0462_conversation_timestamptz"
down_revision = "0465_closed_vocabulary_checks"
branch_labels = None
depends_on = None
backward_compatible = False

_COLUMNS: dict[str, tuple[str, ...]] = {
    "conversations": ("created_at", "updated_at", "last_message_at"),
    "conversation_parts": ("started_at", "completed_at", "replaced_at", "feedback_updated_at"),
    "conversation_runs": ("started_at", "updated_at", "completed_at"),
    "conversation_grants": ("created_at", "updated_at", "revoked_at"),
    "conversation_markers": ("created_at", "updated_at", "resolved_at"),
    "conversation_user_state": ("created_at", "updated_at", "last_read_at"),
    "conversation_context_refs": ("created_at", "updated_at"),
    "conversation_citation_handles": ("created_at",),
    "conversation_system_prompts": ("created_at",),
    "conversation_maintenance_epoch": ("eligible_since",),
    "attachments": ("uploaded_at",),
    "nonblocking_questions": ("created_at", "answered_at"),
    "execution_metrics": ("timestamp",),
}
_CLOCK_DEFAULTS = (("conversation_parts", "started_at"), ("conversation_maintenance_epoch", "eligible_since"))


def _retype(target: str) -> None:
    # A UTC session time zone makes timestamp <-> timestamptz binary-compatible (no table rewrite).
    op.execute("SELECT set_config('TimeZone', 'UTC', true)")
    for table, columns in _COLUMNS.items():
        changes = ", ".join(f'ALTER COLUMN "{column}" TYPE {target}' for column in columns)
        op.execute(f"ALTER TABLE {table} {changes}")


def _clock_defaults(expression: str) -> None:
    for table, column in _CLOCK_DEFAULTS:
        op.execute(f"ALTER TABLE {table} ALTER COLUMN {column} SET DEFAULT {expression}")


def upgrade() -> None:
    _retype("timestamptz")
    _clock_defaults("clock_timestamp()")


def downgrade() -> None:
    _clock_defaults("(clock_timestamp() AT TIME ZONE 'UTC'::text)")
    _retype("timestamp")
