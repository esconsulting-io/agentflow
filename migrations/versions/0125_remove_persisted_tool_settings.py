"""Remove the retired persisted chat tool-selection settings.

Revision ID: 0125_drop_user_tool_settings
Revises: 0124_agent_tool_read_authority
Create Date: 2026-07-10
"""

from alembic import op

revision = "0125_drop_user_tool_settings"
down_revision = "0124_agent_tool_read_authority"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("UPDATE user_settings SET settings = settings - 'tools' WHERE settings ? 'tools'")


def downgrade() -> None:
    # User settings are mutable preferences; removed values cannot be reconstructed.
    pass
