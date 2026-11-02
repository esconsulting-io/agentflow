"""Persist isolated eval-environment state per conversation."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0253_durable_evaluation_environment_sessions"
down_revision = "0252_evaluation_error_categories"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evaluation_environment_sessions",
        sa.Column("conversation_id", sa.String(length=255), nullable=False),
        sa.Column("eval_environment", sa.String(length=255), nullable=False),
        sa.Column("environment_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("next_interaction", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "state_updates",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("next_interaction >= 0", name="check_evaluation_environment_next_interaction"),
        sa.CheckConstraint(
            "jsonb_typeof(state_updates) = 'object'",
            name="check_evaluation_environment_state_updates_object",
        ),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("conversation_id"),
    )


def downgrade() -> None:
    op.drop_table("evaluation_environment_sessions")
