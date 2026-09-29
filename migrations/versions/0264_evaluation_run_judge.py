"""Persist the judge model and reasoning each evaluation run was created with.

Until now every judge attempt dispatched with the ``EvaluationJudgeAgent`` configuration of the moment. Runs now carry
the judge they were created with, so every judge attempt and every rerun uses it. Existing runs take the model their
earliest judge attempt recorded; runs from before judge attempts existed take the judge agent's configured model, so a
rerun of them judges with it. Every existing run's reasoning is backfilled as ``{"mode": "omitted"}`` (the evaluation
sent no reasoning control), because which agent configuration their judges ran with was never recorded.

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

# EvaluationJudgeAgent's configured model (config.settings.DEFAULT_GOAL_JUDGE_LLM_MODEL) here, frozen as data.
JUDGE_AGENT_MODEL_ID = "openai/gpt-5.4-mini"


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
    bind.execute(
        sa.text(
            """
            UPDATE evaluation_runs
            SET judge_model_id = :judge_model_id, judge_reasoning = '{"mode": "omitted"}'::jsonb
            WHERE judge_model_id IS NULL
            """
        ),
        {"judge_model_id": JUDGE_AGENT_MODEL_ID},
    )
    op.alter_column("evaluation_runs", "judge_model_id", nullable=False)
    op.alter_column("evaluation_runs", "judge_reasoning", nullable=False)


def downgrade() -> None:
    op.drop_column("evaluation_runs", "judge_reasoning")
    op.drop_column("evaluation_runs", "judge_model_id")
