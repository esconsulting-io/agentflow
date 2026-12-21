"""Use the maintenance epoch's UTC clock for new conversation parts."""

from alembic import op

revision = "0396_part_started_at_utc"
down_revision = "0395_durable_run_callbacks"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute(
        "ALTER TABLE conversation_parts ALTER COLUMN started_at SET DEFAULT (clock_timestamp() AT TIME ZONE 'UTC')"
    )


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE conversation_parts ALTER COLUMN started_at SET DEFAULT now()")
