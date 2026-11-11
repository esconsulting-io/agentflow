"""Add conversation_parts.replaced_at for soft-replace on regenerate."""

from alembic import op
import sqlalchemy as sa

revision = "0061_conversation_parts_replaced_at"
down_revision = "0060_retire_snowflake_query_result_artifact"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column(
        "conversation_parts",
        sa.Column("replaced_at", sa.DateTime(timezone=False), nullable=True),
    )
    # Partial index aligned with the dominant active-view query shape:
    # ``WHERE conversation_id = ? AND replaced_at IS NULL ORDER BY seq``.
    # Indexing only the active rows keeps the index size bounded as
    # replaced rows accumulate over a conversation's lifetime.
    op.execute(
        sa.text(
            """
            CREATE INDEX IF NOT EXISTS ix_conversation_parts_active_seq
            ON conversation_parts (conversation_id, seq)
            WHERE replaced_at IS NULL
            """
        )
    )


def downgrade() -> None:
    op.execute(sa.text("DROP INDEX IF EXISTS ix_conversation_parts_active_seq"))
    op.drop_column("conversation_parts", "replaced_at")
