"""Retain positive foreground step evidence without inferring historical safety."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0422_foreground_step_recovery"
down_revision = "0421_conversation_run_recovery_changes"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("foreground_approval_checkpoints", sa.Column("step_recovery", JSONB(), nullable=True))
    op.create_check_constraint(
        "foreground_step_recovery_object",
        "foreground_approval_checkpoints",
        "step_recovery IS NULL OR jsonb_typeof(step_recovery)='object'",
    )


def downgrade() -> None:
    raise RuntimeError("Disable new foreground step capture and drain compatible workers; retain recovery evidence")
