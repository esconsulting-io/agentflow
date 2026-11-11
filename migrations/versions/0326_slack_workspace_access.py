"""Explicit workspace-wide Slack bot access; existing installations remain unchanged."""

from alembic import op
import sqlalchemy as sa

revision = "0326_slack_workspace_access"
down_revision = "0325_tool_owned_image_model"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "slack_workspace_access",
        sa.Column("slack_team_id", sa.String(64), primary_key=True),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("updated_by_user_id", sa.String(255), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )


def downgrade() -> None:
    op.drop_table("slack_workspace_access")
