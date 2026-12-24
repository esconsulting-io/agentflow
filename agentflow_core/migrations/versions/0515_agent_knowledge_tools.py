"""Agent knowledge access through assigned tools."""

from alembic import op

revision = "0515_agent_knowledge_tools"
down_revision = "0514_retire_current_time"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SELECT kb_retrieval_options FROM agents LIMIT 0")


def downgrade() -> None:
    op.execute("SELECT retrieval_mode FROM agents LIMIT 0")
