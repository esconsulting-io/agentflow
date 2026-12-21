"""New agents use on-demand knowledge tools; saved retrieval policies are unchanged."""

from alembic import op
import sqlalchemy as sa

revision = "0415_new_agent_retrieval_default"
down_revision = "0414_wiki_citation_handles"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.alter_column("agents", "retrieval_mode", existing_type=sa.String(16), server_default=sa.text("'tool_calls'"))


def downgrade() -> None:
    op.alter_column("agents", "retrieval_mode", existing_type=sa.String(16), server_default=sa.text("'both'"))
