"""Retain reviewed Lab source changes and their exact authorized rollback configuration."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0416_lab_source_changes"
down_revision = "0415_new_agent_retrieval_default"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.create_table(
        "agent_lab_source_changes",
        sa.Column("id", sa.String(255), primary_key=True),
        sa.Column("agent_id", sa.String(255), sa.ForeignKey("agents.id", ondelete="CASCADE"), nullable=False),
        sa.Column("request_id", postgresql.UUID(as_uuid=False), nullable=False),
        sa.Column("request_sha256", sa.String(64), nullable=False),
        sa.Column("actor_user_id", sa.String(255), nullable=False),
        sa.Column("session_id", sa.String(255), nullable=False),
        sa.Column("candidate_id", sa.String(255), nullable=False),
        sa.Column("message_id", sa.String(255), nullable=False),
        sa.Column("before_revision", sa.Integer(), nullable=False),
        sa.Column("after_revision", sa.Integer(), nullable=False),
        sa.Column("before_configuration", postgresql.JSONB(), nullable=False),
        sa.Column("after_configuration", postgresql.JSONB(), nullable=False),
        sa.Column("before_fingerprint", sa.String(64), nullable=False),
        sa.Column("after_fingerprint", sa.String(64), nullable=False),
        sa.Column("validation", postgresql.JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("rollback_request_id", postgresql.UUID(as_uuid=False)),
        sa.Column("rolled_back_by_user_id", sa.String(255)),
        sa.Column("rolled_back_at", sa.DateTime(timezone=True)),
        sa.Column("rollback_revision", sa.Integer()),
        sa.CheckConstraint(
            "before_revision > 0 AND after_revision > before_revision", name="ck_lab_source_change_revision"
        ),
        sa.CheckConstraint(
            "(rollback_request_id IS NULL AND rolled_back_by_user_id IS NULL AND rolled_back_at IS NULL "
            "AND rollback_revision IS NULL) OR (rollback_request_id IS NOT NULL AND rolled_back_by_user_id IS NOT NULL "
            "AND rolled_back_at IS NOT NULL AND rollback_revision IS NOT NULL AND rollback_revision > after_revision)",
            name="ck_lab_source_change_rollback",
        ),
        sa.UniqueConstraint("agent_id", "request_id", name="uq_lab_source_change_request"),
    )
    op.create_index(
        "idx_lab_source_changes_agent_created", "agent_lab_source_changes", ["agent_id", "created_at", "id"]
    )
    op.create_index("idx_lab_source_changes_session", "agent_lab_source_changes", ["session_id", "created_at", "id"])


def downgrade() -> None:
    if op.get_bind().scalar(sa.text("SELECT EXISTS(SELECT FROM agent_lab_source_changes)")):
        raise RuntimeError("Retain reviewed source-change receipts before downgrading")
    op.drop_index("idx_lab_source_changes_agent_created", table_name="agent_lab_source_changes")
    op.drop_index("idx_lab_source_changes_session", table_name="agent_lab_source_changes")
    op.drop_table("agent_lab_source_changes")
