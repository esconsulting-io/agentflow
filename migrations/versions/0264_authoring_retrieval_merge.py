"""Join resource-authoring restoration with agent retrieval configuration.

This revision changes only the graph; Alembic applies or reverses schema and
data operations through the parent revisions.
"""

revision = "0264_authoring_retrieval_merge"
down_revision = ("0263_authoring_turns_merge", "0263_agent_retrieval_mode")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
