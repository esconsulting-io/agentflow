"""Persist the judge model and reasoning each evaluation run was created with.

Until now every judge attempt dispatched with the ``EvaluationJudgeAgent`` configuration of the moment. Runs now carry
the judge they were created with, so every judge attempt and every rerun uses it. Existing runs take the model their
judge attempts recorded; their reasoning is backfilled as ``{"mode": "omitted"}`` (the evaluation sent no reasoning
control), because which agent configuration their judges ran with was never recorded. A run without any judge attempt
has no judge to record, and the upgrade refuses until it is deleted.

Revision ID: 0264_evaluation_run_judge
Revises: 0262_evaluation_tenant_viewer
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0264_evaluation_run_judge"
down_revision = "0262_evaluation_tenant_viewer"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("evaluation_runs", sa.Column("judge_model_id", sa.String(length=255), nullable=True))
    op.add_column(
        "evaluation_runs", sa.Column("judge_reasoning", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
    )
    bind = op.get_bind()
    bind.execute(
        sa.text(
            """
            UPDATE evaluation_runs AS run
            SET judge_model_id = first_judge.model_id,
                judge_reasoning = '{"mode": "omitted"}'::jsonb
            FROM (
                SELECT DISTINCT ON (question.run_id) question.run_id, judge.model_id
                FROM evaluation_judge_attempts AS judge
                JOIN evaluation_candidate_attempts AS attempt ON attempt.id = judge.candidate_attempt_id
                JOIN evaluation_questions AS question ON question.id = attempt.question_id
                ORDER BY question.run_id, judge.created_at, judge.id
            ) AS first_judge
            WHERE first_judge.run_id = run.id
            """
        )
    )
    unjudged = bind.execute(sa.text("SELECT id FROM evaluation_runs WHERE judge_model_id IS NULL")).scalars().all()
    if unjudged:
        raise RuntimeError(
            f"Evaluation runs without any judge attempt cannot record a judge; delete them first: {sorted(unjudged)}"
        )
    op.alter_column("evaluation_runs", "judge_model_id", nullable=False)
    op.alter_column("evaluation_runs", "judge_reasoning", nullable=False)


def downgrade() -> None:
    op.drop_column("evaluation_runs", "judge_reasoning")
    op.drop_column("evaluation_runs", "judge_model_id")
