"""Persist async evaluation run and attempt outcomes."""

from alembic import op
import sqlalchemy as sa

revision = "0251_evaluation_async_attempt_states"
down_revision = "0250_backfill_evaluation_conversation_access"
branch_labels = None
depends_on = None


def upgrade() -> None:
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


def downgrade() -> None:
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
