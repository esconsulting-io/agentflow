"""Persist classified failures for each evaluation attempt."""

from alembic import op
import sqlalchemy as sa

revision = "0252_evaluation_error_categories"
down_revision = "0251_evaluation_async_attempt_states"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("evaluation_candidate_attempts", sa.Column("error_category", sa.String(length=64), nullable=True))
    op.add_column("evaluation_judge_attempts", sa.Column("error_category", sa.String(length=64), nullable=True))


def downgrade() -> None:
    op.drop_column("evaluation_judge_attempts", "error_category")
    op.drop_column("evaluation_candidate_attempts", "error_category")
