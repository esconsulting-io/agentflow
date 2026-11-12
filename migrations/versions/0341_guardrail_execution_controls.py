"""Add guardrail cadence counts and response violation actions."""

from alembic import op
import sqlalchemy as sa

revision = "0341_guardrail_execution_controls"
down_revision = "0340_conversation_origin_type_required"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    for table in ("guardrails", "agent_guardrails"):
        op.add_column(table, sa.Column("cadence_count", sa.Integer(), nullable=False, server_default="1"))
        op.add_column(
            table,
            sa.Column("response_violation_action", sa.String(16), nullable=False, server_default="correct"),
        )
        op.create_check_constraint(f"check_{table}_cadence_count", table, "cadence_count BETWEEN 1 AND 10000")
        op.create_check_constraint(
            f"check_{table}_response_violation_action",
            table,
            "response_violation_action = 'correct' OR "
            "(response_violation_action = 'replace' AND stage = 'response' AND execution_mode = 'blocking')",
        )


def downgrade() -> None:
    for table in ("agent_guardrails", "guardrails"):
        op.drop_constraint(f"check_{table}_response_violation_action", table, type_="check")
        op.drop_constraint(f"check_{table}_cadence_count", table, type_="check")
        op.drop_column(table, "response_violation_action")
        op.drop_column(table, "cadence_count")
