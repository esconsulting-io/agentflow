"""Bind imported evaluation question sets to their eval environments."""

from alembic import op
import sqlalchemy as sa

revision = "0249_evaluation_question_eval_environment"
down_revision = "0248_evaluation_run_question_set_ids"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "evaluation_question_sets",
        sa.Column("eval_environment", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "evaluation_questions",
        sa.Column("eval_environment", sa.String(length=255), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("evaluation_questions", "eval_environment")
    op.drop_column("evaluation_question_sets", "eval_environment")
