"""Bind each Slack self-link OIDC state to the bot whose Slack app issued it."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0315_slack_user_link_state_bot"
down_revision = "0314_image_model_settings"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # States live ten minutes and none can name its issuing app; an in-flight link restarts.
    op.execute("DELETE FROM slack_user_link_oauth_states")
    op.add_column(
        "slack_user_link_oauth_states",
        sa.Column(
            "bot_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("slack_bots.id", ondelete="CASCADE", name="fk_slack_user_link_state_bot"),
            nullable=False,
        ),
    )


def downgrade() -> None:
    op.drop_column("slack_user_link_oauth_states", "bot_id")
