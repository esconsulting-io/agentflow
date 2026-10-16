"""Store evaluation questions as ordered turns, and record failed turns and per-turn verdicts.

A question was one prompt and one expected answer, so a multi-turn scenario could not be packaged or run. A question
is now its ordered user turns, each with the answer it is judged against; the one-turn question is the one-turn case.
Every existing question becomes its single turn. A candidate attempt records the turn its failure happened at, and a
judge attempt records its verdict per turn; every existing verdict judged one turn.

Revision ID: 0266_evaluation_question_turns
Revises: 0265_evaluation_judge_reasoning
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0266_evaluation_question_turns"
down_revision = "0265_evaluation_judge_reasoning"
branch_labels = None
depends_on = None

_QUESTION_TABLES = ("evaluation_question_set_items", "evaluation_questions")


def upgrade() -> None:
    for table in _QUESTION_TABLES:
        op.add_column(table, sa.Column("turns", postgresql.JSONB(astext_type=sa.Text()), nullable=True))
        op.execute(
            f"""
            UPDATE {table}
            SET turns = jsonb_build_array(
                jsonb_build_object('question', question, 'expected_answer', coalesce(expected_answer, ''))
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


def downgrade() -> None:
    op.drop_column("evaluation_judge_attempts", "turn_verdicts")
    op.drop_constraint("check_evaluation_attempt_failed_turn", "evaluation_candidate_attempts", type_="check")
    op.drop_column("evaluation_candidate_attempts", "failed_turn")

    for table in _QUESTION_TABLES:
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
