"""Agent knowledge access through assigned tools."""

from alembic import op
import sqlalchemy as sa

revision = "0516_agent_search_schema"
down_revision = "0515_agent_knowledge_tools"
branch_labels = None
depends_on = None
backward_compatible = True
compatible_after = "0515_agent_knowledge_tools"


def upgrade() -> None:
    op.drop_constraint("ck_agents_retrieval_mode", "agents", type_="check")
    op.drop_column("agents", "retrieval_mode")


def downgrade() -> None:
    op.add_column("agents", sa.Column("retrieval_mode", sa.String(16), server_default="tool_calls", nullable=False))
    op.create_check_constraint(
        "ck_agents_retrieval_mode", "agents", "retrieval_mode IN ('automatic', 'tool_calls', 'both')"
    )
