"""Persist opt-in approval waits before background executable dispatch."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0387_approval_dispatch_wait"
down_revision = "0386_snapshot_provider_blob"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "approval_dispatch_waits",
        sa.Column("job_id", sa.String(), sa.ForeignKey("batch_jobs.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("approval_id", sa.String(), nullable=False, unique=True),
        sa.Column("request", JSONB(), nullable=False),
        sa.Column("parent_call_id", sa.Text(), nullable=True),
        sa.Column("root_call_id", sa.Text(), nullable=True),
        sa.Column("parked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("jsonb_typeof(request) = 'object'", name="approval_dispatch_wait_request_object"),
    )

    op.create_index(
        "approval_dispatch_waits_parked_idx",
        "approval_dispatch_waits",
        ["parked_at", "job_id"],
        postgresql_where=sa.text("parked_at IS NOT NULL"),
    )


def downgrade() -> None:
    raise RuntimeError("Drain durable approval waits before rolling back application code; retain their records")
