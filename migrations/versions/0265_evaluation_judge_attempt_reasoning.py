"""Record the reasoning each evaluation judge attempt dispatches with, beside its model.

A run's judge could only be the run's own, so judge attempts stored just the model. A re-judge may now name another
judge for its attempts, so every judge attempt carries the exact model and reasoning it is sent with, and the history
shows which judge produced which verdict. Every existing judge attempt was dispatched with its run's judge, so it takes
the run's reasoning.

Revision ID: 0265_evaluation_judge_reasoning
Revises: 0263_merge_budget_evaluation
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0265_evaluation_judge_reasoning"
down_revision = "0263_merge_budget_evaluation"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "evaluation_judge_attempts", sa.Column("reasoning", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )
    op.execute(
        """
        UPDATE evaluation_judge_attempts AS judge
        SET reasoning = run.judge_reasoning
        FROM evaluation_candidate_attempts AS attempt
        JOIN evaluation_questions AS question ON question.id = attempt.question_id
        JOIN evaluation_runs AS run ON run.id = question.run_id
        WHERE attempt.id = judge.candidate_attempt_id
        """
    )
    op.alter_column("evaluation_judge_attempts", "reasoning", nullable=False)


def downgrade() -> None:
    op.drop_column("evaluation_judge_attempts", "reasoning")
