"""Join the KB feature history with current retrieval-mode migrations."""

revision = "0264_merge_kb_status_retrieval"
down_revision = ("0262_kb_processing_status", "0263_agent_retrieval_mode")
branch_labels = None
depends_on = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
