"""Raise the former ten-turn agent budget to thirty.

Other configured limits, including the explicit no-model budget zero, stay intact.
"""

from alembic import op
import sqlalchemy as sa

revision = "0229_increase_default_agent_turn_budget"
down_revision = "0228_drop_maintenance_workload_budget"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.alter_column("agents", "max_turns", server_default=sa.text("30"))
    op.execute(sa.text("UPDATE agents SET max_turns = 30 WHERE max_turns = 10"))


def downgrade() -> None:
    # The old ten-turn value was indistinguishable from an explicit selection.
    # Preserve persisted settings on rollback; rewriting every 30 would also
    # change agents explicitly configured to 30 before this migration.
    op.alter_column("agents", "max_turns", server_default=sa.text("10"))
