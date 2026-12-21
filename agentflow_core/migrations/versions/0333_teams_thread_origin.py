"""Allow persisted conversations owned by the Teams channel integration."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0333_teams_thread_origin"
down_revision = "0332_tenant_default_model"
branch_labels = None
depends_on = None
backward_compatible = False

_PREVIOUS_TYPES = (
    "user_chat",
    "embedded_chat",
    "workflow_chat",
    "system_chat",
    "agent_chat",
    "direct_tool_chat",
    "direct_sub_agent_chat",
    "slack_thread",
    "agent_lab",
    "experiment",
)
_CONSTRAINT = "check_conversation_origin_type"


def _replace_constraint(origin_types: tuple[str, ...]) -> None:
    op.drop_constraint(_CONSTRAINT, "conversations", type_="check")
    origin = sa.column("origin_type")
    op.create_check_constraint(_CONSTRAINT, "conversations", sa.or_(origin.is_(None), origin.in_(origin_types)))


def upgrade() -> None:
    _replace_constraint((*_PREVIOUS_TYPES, "teams_thread"))
    op.create_table(
        "teams_bots",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("agent_id", sa.String(255), sa.ForeignKey("agents.id"), nullable=False, unique=True),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("microsoft_tenant_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("client_id", postgresql.UUID(as_uuid=True), nullable=False, unique=True),
        sa.Column("encrypted_client_secret", sa.Text(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("thread_replies_enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
    )
    op.create_table(
        "teams_threads",
        sa.Column("id", sa.String(64), primary_key=True),
        sa.Column(
            "bot_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("teams_bots.id", ondelete="CASCADE"), nullable=False
        ),
        sa.Column("active_job_id", sa.String(255), nullable=True),
    )
    op.create_table(
        "teams_user_links",
        sa.Column(
            "bot_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("teams_bots.id", ondelete="CASCADE"),
            primary_key=True,
        ),
        sa.Column("principal_id", sa.String(255), primary_key=True),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("microsoft_user_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.UniqueConstraint("bot_id", "email", name="uq_teams_user_link_email"),
        sa.UniqueConstraint("bot_id", "microsoft_user_id", name="uq_teams_user_link_microsoft_user"),
    )


def downgrade() -> None:
    existing = op.get_bind().execute(sa.text("SELECT 1 FROM conversations WHERE origin_type = 'teams_thread' LIMIT 1"))
    if existing.first() is not None:
        raise RuntimeError("Cannot remove the Teams conversation origin while Teams conversations exist.")
    op.drop_table("teams_user_links")
    op.drop_table("teams_threads")
    op.drop_table("teams_bots")
    _replace_constraint(_PREVIOUS_TYPES)
