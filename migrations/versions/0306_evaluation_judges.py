"""Evaluation candidate reasoning identity, run judges, judge reasoning and multi-turn questions.

Revision ID: 0306_evaluation_judges
Revises: 0305_evaluation_run_spend_cap

Consolidates the evaluation stack's step migrations (0260, 0264, 0265, 0266 on the
#1843 branch) into one revision on the integration chain; each step body is kept verbatim below.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0306_evaluation_judges"
down_revision = "0305_evaluation_run_spend_cap"
branch_labels = None
depends_on = None
backward_compatible = False


# --- step: 0260_evaluation_candidate_reasoning_identity ---


def _upgrade_evaluation_candidate_reasoning_identity() -> None:
    op.drop_constraint(
        "uq_evaluation_candidate_attempt_question_model_number",
        "evaluation_candidate_attempts",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_evaluation_candidate_attempt_model_reasoning_number",
        "evaluation_candidate_attempts",
        ["question_id", "model_id", "reasoning", "attempt_number"],
    )


def _downgrade_evaluation_candidate_reasoning_identity() -> None:
    shared_model_count = (
        op.get_bind()
        .exec_driver_sql(
            "SELECT COUNT(*) FROM (SELECT 1 FROM evaluation_candidate_attempts "
            "GROUP BY question_id, model_id, attempt_number HAVING COUNT(*) > 1) AS shared"
        )
        .scalar_one()
    )
    if shared_model_count:
        raise RuntimeError(
            f"Cannot restore model-only candidate uniqueness while {shared_model_count} question attempt(s) "
            "compare reasoning settings of one model. Delete those evaluation runs before downgrading."
        )
    op.drop_constraint(
        "uq_evaluation_candidate_attempt_model_reasoning_number",
        "evaluation_candidate_attempts",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_evaluation_candidate_attempt_question_model_number",
        "evaluation_candidate_attempts",
        ["question_id", "model_id", "attempt_number"],
    )


# --- step: 0264_evaluation_run_judge ---


# EvaluationJudgeAgent's configured model (config.settings.DEFAULT_GOAL_JUDGE_LLM_MODEL) here, frozen as data.
_evaluation_run_judge_JUDGE_AGENT_MODEL_ID = "openai/gpt-5.4-mini"


def _upgrade_evaluation_run_judge() -> None:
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
        {"judge_model_id": _evaluation_run_judge_JUDGE_AGENT_MODEL_ID},
    )
    op.alter_column("evaluation_runs", "judge_model_id", nullable=False)
    op.alter_column("evaluation_runs", "judge_reasoning", nullable=False)


def _downgrade_evaluation_run_judge() -> None:
    op.drop_column("evaluation_runs", "judge_reasoning")
    op.drop_column("evaluation_runs", "judge_model_id")


# --- step: 0265_evaluation_judge_attempt_reasoning ---


def _upgrade_evaluation_judge_attempt_reasoning() -> None:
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


def _downgrade_evaluation_judge_attempt_reasoning() -> None:
    op.drop_column("evaluation_judge_attempts", "reasoning")


# --- step: 0266_evaluation_question_turns ---


_evaluation_question_turns_QUESTION_TABLES = ("evaluation_question_set_items", "evaluation_questions")


def _upgrade_evaluation_question_turns() -> None:
    for table in _evaluation_question_turns_QUESTION_TABLES:
        op.add_column(table, sa.Column("turns", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
        # Preserve historical absence. Already-applied versions that replaced NULL with '' cannot be reconstructed.
        op.execute(
            f"""
            UPDATE {table}
            SET turns = jsonb_build_array(
                jsonb_build_object('question', question, 'expected_answer', expected_answer)
            )
            """
        )
        op.alter_column(table, "turns", nullable=False)
        op.drop_column(table, "expected_answer")
        op.drop_column(table, "question")

    op.add_column("evaluation_candidate_attempts", sa.Column("failed_turn", sa.Integer(), nullable=True))
    op.create_check_constraint(
        "check_evaluation_attempt_failed_turn", "evaluation_candidate_attempts", "failed_turn >= 1"
    )

    op.add_column(
        "evaluation_judge_attempts",
        sa.Column("turn_verdicts", postgresql.JSONB(astext_type=sa.Text()), nullable=True),
    )
    op.execute(
        """
        UPDATE evaluation_judge_attempts
        SET turn_verdicts = jsonb_build_array(
            jsonb_build_object('turn', 1, 'verdict', verdict -> 'verdict', 'reason', verdict -> 'reason')
        )
        WHERE verdict IS NOT NULL
        """
    )


def _downgrade_evaluation_question_turns() -> None:
    op.drop_column("evaluation_judge_attempts", "turn_verdicts")
    op.drop_constraint("check_evaluation_attempt_failed_turn", "evaluation_candidate_attempts", type_="check")
    op.drop_column("evaluation_candidate_attempts", "failed_turn")

    for table in _evaluation_question_turns_QUESTION_TABLES:
        op.add_column(table, sa.Column("question", sa.Text(), nullable=True))
        op.add_column(table, sa.Column("expected_answer", sa.Text(), nullable=True))
        op.execute(
            f"""
            UPDATE {table}
            SET question = turns -> 0 ->> 'question', expected_answer = turns -> 0 ->> 'expected_answer'
            """
        )
        op.alter_column(table, "question", nullable=False)
        op.drop_column(table, "turns")
    op.alter_column("evaluation_question_set_items", "expected_answer", nullable=False)


def upgrade() -> None:
    _upgrade_evaluation_candidate_reasoning_identity()
    _upgrade_evaluation_run_judge()
    _upgrade_evaluation_judge_attempt_reasoning()
    _upgrade_evaluation_question_turns()


def downgrade() -> None:
    _downgrade_evaluation_question_turns()
    _downgrade_evaluation_judge_attempt_reasoning()
    _downgrade_evaluation_run_judge()
    _downgrade_evaluation_candidate_reasoning_identity()
