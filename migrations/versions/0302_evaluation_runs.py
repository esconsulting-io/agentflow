"""Evaluation runs, questions, model candidates and judge attempts.

Revision ID: 0302_evaluation_runs
Revises: 0301_experiment_origin

Consolidates the evaluation stack's step migrations (0242, 0243, 0244, 0245, 0246 on the
#1843 branch) into one revision on the integration chain; each step body is kept verbatim below.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0302_evaluation_runs"
down_revision = "0301_experiment_origin"
branch_labels = None
depends_on = None
backward_compatible = False


# --- step: 0242_evaluation_run_matrix ---


def _upgrade_evaluation_run_matrix() -> None:
    op.create_table(
        "evaluation_runs",
        sa.Column("id", sa.String(length=255), nullable=False),
        sa.Column("owner_user_id", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=32), server_default="running", nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('running', 'completed', 'failed')",
            name="check_evaluation_run_status",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_evaluation_runs_owner_created",
        "evaluation_runs",
        ["owner_user_id", "created_at"],
    )

    op.create_table(
        "evaluation_questions",
        sa.Column("id", sa.String(length=255), nullable=False),
        sa.Column("run_id", sa.String(length=255), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["evaluation_runs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_id", "position", name="uq_evaluation_questions_run_position"),
    )
    op.create_index(
        "idx_evaluation_questions_run",
        "evaluation_questions",
        ["run_id", "position"],
    )

    op.create_table(
        "evaluation_candidate_attempts",
        sa.Column("id", sa.String(length=255), nullable=False),
        sa.Column("question_id", sa.String(length=255), nullable=False),
        sa.Column("agent_id", sa.String(length=255), nullable=False),
        sa.Column("agent_position", sa.Integer(), nullable=False),
        sa.Column("attempt_number", sa.Integer(), server_default="1", nullable=False),
        sa.Column("conversation_id", sa.String(length=255), nullable=True),
        sa.Column("status", sa.String(length=32), server_default="pending", nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("attempt_number >= 1", name="check_evaluation_attempt_number"),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed')",
            name="check_evaluation_attempt_status",
        ),
        sa.ForeignKeyConstraint(["question_id"], ["evaluation_questions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "question_id",
            "agent_id",
            "attempt_number",
            name="uq_evaluation_candidate_attempt_question_agent_number",
        ),
    )
    op.create_index(
        "idx_evaluation_candidate_attempts_question",
        "evaluation_candidate_attempts",
        ["question_id", "agent_position", "attempt_number"],
    )


def _downgrade_evaluation_run_matrix() -> None:
    bind = op.get_bind()
    existing_count = (
        bind.execute(
            sa.text(
                "SELECT COUNT(*) FROM evaluation_runs "
                "UNION ALL SELECT COUNT(*) FROM evaluation_questions "
                "UNION ALL SELECT COUNT(*) FROM evaluation_candidate_attempts"
            )
        )
        .scalars()
        .all()
    )
    if any(existing_count):
        raise RuntimeError(
            "Cannot remove evaluation run tables while evaluation records exist. "
            "Delete evaluation runs before downgrading."
        )

    op.drop_index("idx_evaluation_candidate_attempts_question", table_name="evaluation_candidate_attempts")
    op.drop_table("evaluation_candidate_attempts")
    op.drop_index("idx_evaluation_questions_run", table_name="evaluation_questions")
    op.drop_table("evaluation_questions")
    op.drop_index("idx_evaluation_runs_owner_created", table_name="evaluation_runs")
    op.drop_table("evaluation_runs")


# --- step: 0243_evaluation_question_expected_answer ---


def _upgrade_evaluation_question_expected_answer() -> None:
    # Existing runs predate the expected-answer contract. Keep their missing
    # reference answer explicit; new API-created questions require the field.
    op.add_column(
        "evaluation_questions",
        sa.Column("expected_answer", sa.Text(), nullable=True),
    )


def _downgrade_evaluation_question_expected_answer() -> None:
    op.drop_column("evaluation_questions", "expected_answer")


# --- step: 0244_evaluation_model_candidates ---


def _upgrade_evaluation_model_candidates() -> None:
    op.add_column(
        "evaluation_candidate_attempts",
        sa.Column("model_id", sa.String(length=255), nullable=True),
    )
    op.alter_column(
        "evaluation_candidate_attempts",
        "agent_position",
        new_column_name="candidate_position",
    )
    op.drop_index(
        "idx_evaluation_candidate_attempts_question",
        table_name="evaluation_candidate_attempts",
    )
    op.create_index(
        "idx_evaluation_candidate_attempts_question",
        "evaluation_candidate_attempts",
        ["question_id", "candidate_position", "attempt_number"],
    )


def _downgrade_evaluation_model_candidates() -> None:
    existing_count = (
        op.get_bind()
        .execute(sa.text("SELECT COUNT(*) FROM evaluation_candidate_attempts WHERE model_id IS NOT NULL"))
        .scalar_one()
    )
    if existing_count:
        raise RuntimeError(
            f"Cannot drop persisted evaluation model IDs while {existing_count} candidate attempt(s) use them. "
            "Delete evaluation runs before downgrading."
        )

    op.drop_index(
        "idx_evaluation_candidate_attempts_question",
        table_name="evaluation_candidate_attempts",
    )
    op.alter_column(
        "evaluation_candidate_attempts",
        "candidate_position",
        new_column_name="agent_position",
    )
    op.drop_column("evaluation_candidate_attempts", "model_id")
    op.create_index(
        "idx_evaluation_candidate_attempts_question",
        "evaluation_candidate_attempts",
        ["question_id", "agent_position", "attempt_number"],
    )


# --- step: 0245_evaluation_candidate_model_uniqueness ---


def _upgrade_evaluation_candidate_model_uniqueness() -> None:
    op.drop_constraint(
        "uq_evaluation_candidate_attempt_question_agent_number",
        "evaluation_candidate_attempts",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_evaluation_candidate_attempt_question_model_number",
        "evaluation_candidate_attempts",
        ["question_id", "model_id", "attempt_number"],
    )


def _downgrade_evaluation_candidate_model_uniqueness() -> None:
    existing_count = (
        op.get_bind()
        .exec_driver_sql("SELECT COUNT(*) FROM evaluation_candidate_attempts WHERE model_id IS NOT NULL")
        .scalar_one()
    )
    if existing_count:
        raise RuntimeError(
            f"Cannot restore agent-based uniqueness while {existing_count} candidate attempt(s) use model IDs. "
            "Delete evaluation runs before downgrading."
        )

    op.drop_constraint(
        "uq_evaluation_candidate_attempt_question_model_number",
        "evaluation_candidate_attempts",
        type_="unique",
    )
    op.create_unique_constraint(
        "uq_evaluation_candidate_attempt_question_agent_number",
        "evaluation_candidate_attempts",
        ["question_id", "agent_id", "attempt_number"],
    )


# --- step: 0246_evaluation_judge_attempts ---


def _upgrade_evaluation_judge_attempts() -> None:
    op.create_table(
        "evaluation_judge_attempts",
        sa.Column("id", sa.String(length=255), nullable=False),
        sa.Column("candidate_attempt_id", sa.String(length=255), nullable=False),
        sa.Column("judge_agent_id", sa.String(length=255), nullable=False),
        sa.Column("model_id", sa.String(length=255), nullable=False),
        sa.Column("attempt_number", sa.Integer(), server_default="1", nullable=False),
        sa.Column("conversation_id", sa.String(length=255), nullable=True),
        sa.Column("status", sa.String(length=32), server_default="pending", nullable=False),
        sa.Column("verdict", postgresql.JSONB(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "attempt_number >= 1",
            name="check_evaluation_judge_attempt_number",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed')",
            name="check_evaluation_judge_attempt_status",
        ),
        sa.ForeignKeyConstraint(
            ["candidate_attempt_id"],
            ["evaluation_candidate_attempts.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "candidate_attempt_id",
            "judge_agent_id",
            "model_id",
            "attempt_number",
            name="uq_evaluation_judge_attempt_candidate_agent_model_number",
        ),
    )
    op.create_index(
        "idx_evaluation_judge_attempts_candidate",
        "evaluation_judge_attempts",
        ["candidate_attempt_id", "attempt_number"],
    )


def _downgrade_evaluation_judge_attempts() -> None:
    existing_count = op.get_bind().execute(sa.text("SELECT COUNT(*) FROM evaluation_judge_attempts")).scalar_one()
    if existing_count:
        raise RuntimeError(
            "Cannot remove evaluation judge attempts while evaluation records exist. "
            "Delete evaluation runs before downgrading."
        )

    op.drop_index("idx_evaluation_judge_attempts_candidate", table_name="evaluation_judge_attempts")
    op.drop_table("evaluation_judge_attempts")


def upgrade() -> None:
    _upgrade_evaluation_run_matrix()
    _upgrade_evaluation_question_expected_answer()
    _upgrade_evaluation_model_candidates()
    _upgrade_evaluation_candidate_model_uniqueness()
    _upgrade_evaluation_judge_attempts()


def downgrade() -> None:
    _downgrade_evaluation_judge_attempts()
    _downgrade_evaluation_candidate_model_uniqueness()
    _downgrade_evaluation_model_candidates()
    _downgrade_evaluation_question_expected_answer()
    _downgrade_evaluation_run_matrix()
