"""Merge scoped knowledge-base and conversation-topic migration heads."""

revision = "0247_merge_kb_topic_heads"
down_revision = (
    "0245_scope_local_knowledge_base_names",
    "0246_conversation_topic_colors",
)
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    """Join the two migration histories without changing schema or data."""


def downgrade() -> None:
    """Restore the two independent migration heads."""
