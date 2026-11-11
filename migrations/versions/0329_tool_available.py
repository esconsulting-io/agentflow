"""Tools carry an ``available`` workspace switch and an ``archived_at`` deletion marker.

``tools.is_active`` covered both meanings, told apart by ``extra_metadata.inactive_reason`` (``global_disabled`` for the
workspace switch, ``deleted`` for deletion) and, for system tools no longer registered in code,
``configuration.disabled_reason = 'removed_from_code'``. An inactive row whose reason is not ``global_disabled`` is
archived. Archived rows stay so saved conversations and evaluation snapshots that reference them still resolve.
"""

from alembic import op
import sqlalchemy as sa

revision = "0329_tool_available"
down_revision = "0328_mention_type_available"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.add_column("tools", sa.Column("available", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.add_column("tools", sa.Column("archived_at", sa.DateTime(), nullable=True))
    op.execute(
        """
        UPDATE tools
        SET available = is_active OR extra_metadata->>'inactive_reason' IS DISTINCT FROM 'global_disabled',
            archived_at = CASE
                WHEN NOT is_active AND extra_metadata->>'inactive_reason' IS DISTINCT FROM 'global_disabled'
                THEN updated_at
            END
        """
    )
    op.execute(
        "UPDATE tools SET extra_metadata = extra_metadata - 'inactive_reason' WHERE extra_metadata ? 'inactive_reason'"
    )
    op.execute(
        """
        UPDATE tools SET configuration = configuration - 'disabled_reason'
        WHERE jsonb_typeof(configuration) = 'object' AND configuration->>'disabled_reason' = 'removed_from_code'
        """
    )
    op.drop_index("idx_tools_is_active", table_name="tools")
    op.drop_column("tools", "is_active")
    op.create_index("idx_tools_available_archived", "tools", ["available", "archived_at"])


def downgrade() -> None:
    op.drop_index("idx_tools_available_archived", table_name="tools")
    op.add_column("tools", sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()))
    op.execute(
        """
        UPDATE tools
        SET is_active = available AND archived_at IS NULL,
            extra_metadata = CASE
                WHEN archived_at IS NOT NULL AND source <> 'system'
                THEN extra_metadata || '{"inactive_reason": "deleted"}'::jsonb
                WHEN NOT available THEN extra_metadata || '{"inactive_reason": "global_disabled"}'::jsonb
                ELSE extra_metadata
            END,
            configuration = CASE
                WHEN archived_at IS NOT NULL AND source = 'system'
                THEN COALESCE(configuration, '{}'::jsonb) || '{"disabled_reason": "removed_from_code"}'::jsonb
                ELSE configuration
            END
        """
    )
    op.drop_column("tools", "archived_at")
    op.drop_column("tools", "available")
    op.create_index("idx_tools_is_active", "tools", ["is_active"])
