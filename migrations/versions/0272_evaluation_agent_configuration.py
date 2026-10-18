"""Preserve the authored agent configuration used by new evaluation runs."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0272_eval_agent_configuration"
down_revision = "0271_merge_evals_and_main"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("evaluation_runs", sa.Column("agent_configuration", postgresql.JSONB(), nullable=True))


def downgrade() -> None:
    if (
        op.get_bind()
        .execute(sa.text("SELECT EXISTS (SELECT 1 FROM evaluation_runs WHERE agent_configuration IS NOT NULL)"))
        .scalar_one()
    ):
        raise RuntimeError("Saved evaluation agent configurations must be preserved; downgrade is unavailable")
    op.drop_column("evaluation_runs", "agent_configuration")
