"""Persist the model for each evaluation candidate attempt."""

from alembic import op
import sqlalchemy as sa

revision = "0244_evaluation_model_candidates"
down_revision = "0243_evaluation_question_expected_answer"
branch_labels = None
depends_on = None


def upgrade() -> None:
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


def downgrade() -> None:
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
