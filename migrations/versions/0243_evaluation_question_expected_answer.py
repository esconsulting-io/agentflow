"""Store expected answers for evaluation questions."""

from alembic import op
import sqlalchemy as sa

revision = "0243_evaluation_question_expected_answer"
down_revision = "0242_evaluation_run_matrix"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Existing runs predate the expected-answer contract. Keep their missing
    # reference answer explicit; new API-created questions require the field.
    op.add_column(
        "evaluation_questions",
        sa.Column("expected_answer", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("evaluation_questions", "expected_answer")
