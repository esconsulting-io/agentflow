"""Seek personal memory management pages without traversing their preceding rows."""

from alembic import op
import sqlalchemy as sa

revision = "0429_memory_management_cursor"
down_revision = "0428_evaluation_tool_effects_mode"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.create_index(
            "idx_memories_management_cursor",
            "memories",
            [
                "owner_user_id",
                "scope_partition_key",
                sa.text("(CASE WHEN kind = 'core' THEN 1 ELSE 0 END) DESC"),
                sa.text("(CASE WHEN scope = 'user' THEN 1 ELSE 0 END) DESC"),
                sa.text("updated_at DESC"),
                sa.text("id DESC"),
            ],
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.drop_index("idx_memories_management_cursor", table_name="memories", postgresql_concurrently=True)
