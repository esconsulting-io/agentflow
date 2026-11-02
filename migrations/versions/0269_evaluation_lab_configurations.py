"""Freeze Lab configurations and their evaluation lineage."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0269_evaluation_lab_configurations"
down_revision = "0268_evaluation_scenario_metadata"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("evaluation_runs", sa.Column("source_evaluation", postgresql.JSONB(), nullable=True))
    op.add_column("evaluation_runs", sa.Column("judge_request_overrides", postgresql.JSONB(), nullable=True))
    op.add_column("evaluation_candidate_attempts", sa.Column("request_overrides", postgresql.JSONB(), nullable=True))
    op.add_column("evaluation_candidate_attempts", sa.Column("label", sa.String(255), nullable=True))
    op.drop_constraint(
        "uq_evaluation_candidate_attempt_model_reasoning_number", "evaluation_candidate_attempts", type_="unique"
    )
    op.create_index(
        "idx_evaluation_runs_lab_session",
        "evaluation_runs",
        [sa.text("(source_evaluation ->> 'session_id')")],
        postgresql_where=sa.text("source_evaluation IS NOT NULL"),
    )
    op.create_unique_constraint(
        "uq_evaluation_candidate_attempt_position_number",
        "evaluation_candidate_attempts",
        ["question_id", "candidate_position", "attempt_number"],
    )


def downgrade() -> None:
    # Returning to the old schema would discard durable configuration/lineage.
    if (
        op.get_bind()
        .execute(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM evaluation_runs "
                "WHERE source_evaluation IS NOT NULL OR judge_request_overrides IS NOT NULL) "
                "OR EXISTS (SELECT 1 FROM evaluation_candidate_attempts "
                "WHERE request_overrides IS NOT NULL OR label IS NOT NULL)"
            )
        )
        .scalar_one()
    ):
        raise RuntimeError("Lab evaluation records must be preserved; downgrade is unavailable")
    op.drop_constraint(
        "uq_evaluation_candidate_attempt_position_number", "evaluation_candidate_attempts", type_="unique"
    )
    op.create_unique_constraint(
        "uq_evaluation_candidate_attempt_model_reasoning_number",
        "evaluation_candidate_attempts",
        ["question_id", "model_id", "reasoning", "attempt_number"],
    )
    op.drop_column("evaluation_candidate_attempts", "label")
    op.drop_column("evaluation_candidate_attempts", "request_overrides")
    op.drop_index("idx_evaluation_runs_lab_session", table_name="evaluation_runs")
    op.drop_column("evaluation_runs", "source_evaluation")
    op.drop_column("evaluation_runs", "judge_request_overrides")
