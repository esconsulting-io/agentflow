"""Index eligible history without blocking writes, then persist topic colors."""

from alembic import op
import sqlalchemy as sa

revision = "0246_conversation_topic_colors"
down_revision = "0245_conversation_topics"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # Commit 0245 (including its version stamp) before the historical scan.
    # A failed concurrent build can then resume here without recreating tables.
    with op.get_context().autocommit_block():
        if not op.get_context().as_sql:
            valid = (
                op.get_bind()
                .execute(
                    sa.text(
                        "SELECT indisvalid FROM pg_index "
                        "WHERE indexrelid=to_regclass('conversation_topic_eligible_idx')"
                    )
                )
                .scalar_one_or_none()
            )
            if valid is False:
                op.execute("DROP INDEX CONCURRENTLY conversation_topic_eligible_idx")
        op.execute(
            "CREATE INDEX CONCURRENTLY IF NOT EXISTS conversation_topic_eligible_idx "
            "ON conversations(last_message_at, id) "
            "WHERE is_active AND owner_user_id IS NOT NULL AND scope_partition_key IS NULL"
        )
    op.execute("ALTER TABLE conversation_topics ADD COLUMN color text NOT NULL DEFAULT '#4285F4'")
    op.execute("UPDATE conversation_topics SET color='#616161' WHERE id='other'")
    op.execute(
        "ALTER TABLE conversation_topics ADD CONSTRAINT conversation_topic_color_check "
        "CHECK (color ~ '^#[0-9A-Fa-f]{6}$')"
    )


def downgrade() -> None:
    op.drop_column("conversation_topics", "color")
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY conversation_topic_eligible_idx")
