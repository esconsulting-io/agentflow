"""Preserve accepted effects policy on reusable questions and frozen evaluation inputs."""

from alembic import op
import sqlalchemy as sa

revision = "0428_evaluation_tool_effects_mode"
down_revision = "0427_saved_agent_definition_receipts"
branch_labels = None
depends_on = None
backward_compatible = True

_TABLES = ("evaluation_question_set_items", "evaluation_questions")


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout='5s'")
    op.execute("SET LOCAL statement_timeout='30s'")
    for table in _TABLES:
        op.add_column(table, sa.Column("tool_effects_mode", sa.String(16), nullable=True))
        op.create_check_constraint(f"{table}_effects_mode_check", table, "tool_effects_mode IN ('live','isolated')")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout='5s'")
    # Keep the check and column removal under the same write fence.
    for table in _TABLES:
        op.execute(sa.text(f"LOCK TABLE {table} IN ACCESS EXCLUSIVE MODE"))
    for table in _TABLES:
        if op.get_bind().scalar(sa.text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE tool_effects_mode IS NOT NULL)")):
            raise RuntimeError(
                "Recorded evaluation effects policy must be retained; cannot downgrade populated questions"
            )
    for table in reversed(_TABLES):
        op.drop_constraint(f"{table}_effects_mode_check", table, type_="check")
        op.drop_column(table, "tool_effects_mode")
