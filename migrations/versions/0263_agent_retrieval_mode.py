"""Separate automatic KB search from agent-directed retrieval."""

from alembic import op
import sqlalchemy as sa

revision = "0263_agent_retrieval_mode"
down_revision = "0262_agent_default_turns_25"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column("agents", sa.Column("retrieval_mode", sa.String(16), nullable=False, server_default="both"))
    op.create_check_constraint(
        "ck_agents_retrieval_mode", "agents", "retrieval_mode IN ('automatic', 'tool_calls', 'both')"
    )


def downgrade() -> None:
    op.drop_constraint("ck_agents_retrieval_mode", "agents", type_="check")
    op.drop_column("agents", "retrieval_mode")
