"""Retain positive ordinary foreground join recovery tickets."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0430_foreground_continuation"
down_revision = "0429_memory_management_cursor"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.create_table(
        "foreground_continuations",
        sa.Column(
            "run_id", sa.String(255), sa.ForeignKey("conversation_runs.id", ondelete="CASCADE"), primary_key=True
        ),
        sa.Column(
            "job_id", sa.String(), sa.ForeignKey("batch_jobs.id", ondelete="CASCADE"), nullable=False, unique=True
        ),
        sa.Column("checkpoint", JSONB(), nullable=False),
        sa.Column("issuer", JSONB(), nullable=False),
        sa.Column("phase", sa.String(32), nullable=False),
        sa.Column("generations", JSONB(), nullable=False),
        sa.CheckConstraint("jsonb_typeof(checkpoint)='object'", name="foreground_continuation_checkpoint_object"),
        sa.CheckConstraint("jsonb_typeof(issuer)='object'", name="foreground_continuation_issuer_object"),
        sa.CheckConstraint("jsonb_typeof(generations)='array'", name="foreground_continuation_generations_array"),
        sa.CheckConstraint("phase IN ('joined','model_dispatching')", name="foreground_continuation_phase"),
    )


def downgrade() -> None:
    raise RuntimeError("Disable capture and drain recovery workers; retain accepted continuation evidence")
