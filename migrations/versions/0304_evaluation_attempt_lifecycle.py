"""Evaluation attempt states, error categories, environment sessions, answers and reasoning.

Revision ID: 0304_evaluation_attempt_lifecycle
Revises: 0303_evaluation_question_sets

Consolidates the evaluation stack's step migrations (0251, 0252, 0253, 0254, 0255 on the
#1843 branch) into one revision on the integration chain; each step body is kept verbatim below.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0304_evaluation_attempt_lifecycle"
down_revision = "0303_evaluation_question_sets"
branch_labels = None
depends_on = None
backward_compatible = False


# --- step: 0251_evaluation_async_attempt_states ---


def _upgrade_evaluation_async_attempt_states() -> None:
    op.add_column("evaluation_runs", sa.Column("active_job_id", sa.String(length=255), nullable=True))
    op.drop_constraint("check_evaluation_run_status", "evaluation_runs", type_="check")
    op.drop_constraint("check_evaluation_attempt_status", "evaluation_candidate_attempts", type_="check")
    op.drop_constraint("check_evaluation_judge_attempt_status", "evaluation_judge_attempts", type_="check")
    op.alter_column("evaluation_runs", "status", server_default="queued")
    op.create_check_constraint(
        "check_evaluation_run_status",
        "evaluation_runs",
        "status IN ('queued', 'running', 'completed', 'failed', 'cancelled')",
    )
    op.create_check_constraint(
        "check_evaluation_attempt_status",
        "evaluation_candidate_attempts",
        "status IN ('pending', 'running', 'completed', 'failed', 'unknown', 'not_run')",
    )
    op.create_check_constraint(
        "check_evaluation_judge_attempt_status",
        "evaluation_judge_attempts",
        "status IN ('pending', 'running', 'completed', 'failed', 'unknown', 'not_run')",
    )


def _downgrade_evaluation_async_attempt_states() -> None:
    bind = op.get_bind()
    invalid = bind.execute(
        sa.text(
            """
            SELECT EXISTS (SELECT 1 FROM evaluation_runs WHERE status IN ('queued', 'cancelled'))
                OR EXISTS (SELECT 1 FROM evaluation_runs WHERE active_job_id IS NOT NULL)
                OR EXISTS (
                    SELECT 1 FROM evaluation_candidate_attempts WHERE status IN ('unknown', 'not_run')
                )
                OR EXISTS (
                    SELECT 1 FROM evaluation_judge_attempts WHERE status IN ('unknown', 'not_run')
                )
            """
        )
    ).scalar_one()
    if invalid:
        raise RuntimeError("Cannot downgrade evaluation lifecycle while new statuses are persisted")

    op.drop_constraint("check_evaluation_run_status", "evaluation_runs", type_="check")
    op.drop_constraint("check_evaluation_attempt_status", "evaluation_candidate_attempts", type_="check")
    op.drop_constraint("check_evaluation_judge_attempt_status", "evaluation_judge_attempts", type_="check")
    op.alter_column("evaluation_runs", "status", server_default="running")
    op.drop_column("evaluation_runs", "active_job_id")
    op.create_check_constraint(
        "check_evaluation_run_status",
        "evaluation_runs",
        "status IN ('running', 'completed', 'failed')",
    )
    op.create_check_constraint(
        "check_evaluation_attempt_status",
        "evaluation_candidate_attempts",
        "status IN ('pending', 'running', 'completed', 'failed')",
    )
    op.create_check_constraint(
        "check_evaluation_judge_attempt_status",
        "evaluation_judge_attempts",
        "status IN ('pending', 'running', 'completed', 'failed')",
    )


# --- step: 0252_evaluation_error_categories ---


def _upgrade_evaluation_error_categories() -> None:
    op.add_column("evaluation_candidate_attempts", sa.Column("error_category", sa.String(length=64), nullable=True))
    op.add_column("evaluation_judge_attempts", sa.Column("error_category", sa.String(length=64), nullable=True))


def _downgrade_evaluation_error_categories() -> None:
    op.drop_column("evaluation_judge_attempts", "error_category")
    op.drop_column("evaluation_candidate_attempts", "error_category")


# --- step: 0253_durable_evaluation_environment_sessions ---


def _upgrade_durable_evaluation_environment_sessions() -> None:
    op.create_table(
        "evaluation_environment_sessions",
        sa.Column("conversation_id", sa.String(length=255), nullable=False),
        sa.Column("eval_environment", sa.String(length=255), nullable=False),
        sa.Column("environment_fingerprint", sa.String(length=64), nullable=False),
        sa.Column("next_interaction", sa.Integer(), server_default="0", nullable=False),
        sa.Column(
            "state_updates",
            postgresql.JSONB(),
            server_default=sa.text("'{}'::jsonb"),
            nullable=False,
        ),
        sa.Column("updated_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.CheckConstraint("next_interaction >= 0", name="check_evaluation_environment_next_interaction"),
        sa.CheckConstraint(
            "jsonb_typeof(state_updates) = 'object'",
            name="check_evaluation_environment_state_updates_object",
        ),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("conversation_id"),
    )


def _downgrade_durable_evaluation_environment_sessions() -> None:
    op.drop_table("evaluation_environment_sessions")


# --- step: 0254_persist_evaluation_candidate_answers ---


def _upgrade_persist_evaluation_candidate_answers() -> None:
    op.add_column("evaluation_candidate_attempts", sa.Column("candidate_answer", sa.Text(), nullable=True))


def _downgrade_persist_evaluation_candidate_answers() -> None:
    bind = op.get_bind()
    stored_answers = bind.execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM evaluation_candidate_attempts WHERE candidate_answer IS NOT NULL)")
    ).scalar_one()
    if stored_answers:
        raise RuntimeError("Cannot downgrade while persisted evaluation candidate answers would be lost")
    op.drop_column("evaluation_candidate_attempts", "candidate_answer")


# --- step: 0255_evaluation_candidate_reasoning ---


def _upgrade_evaluation_candidate_reasoning() -> None:
    op.add_column(
        "evaluation_candidate_attempts",
        sa.Column(
            "reasoning",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text('\'{"mode": "omitted"}\'::jsonb'),
        ),
    )


def _downgrade_evaluation_candidate_reasoning() -> None:
    bind = op.get_bind()
    configured = bind.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM evaluation_candidate_attempts "
            'WHERE reasoning <> \'{"mode": "omitted"}\'::jsonb)'
        )
    ).scalar_one()
    if configured:
        raise RuntimeError("Cannot downgrade while candidate reasoning configuration would be lost")
    op.drop_column("evaluation_candidate_attempts", "reasoning")


def upgrade() -> None:
    _upgrade_evaluation_async_attempt_states()
    _upgrade_evaluation_error_categories()
    _upgrade_durable_evaluation_environment_sessions()
    _upgrade_persist_evaluation_candidate_answers()
    _upgrade_evaluation_candidate_reasoning()


def downgrade() -> None:
    _downgrade_evaluation_candidate_reasoning()
    _downgrade_persist_evaluation_candidate_answers()
    _downgrade_durable_evaluation_environment_sessions()
    _downgrade_evaluation_error_categories()
    _downgrade_evaluation_async_attempt_states()
