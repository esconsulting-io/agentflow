"""Allow one selected agent to run each question with multiple models."""

from alembic import op

revision = "0245_evaluation_candidate_model_uniqueness"
down_revision = "0244_evaluation_model_candidates"
branch_labels = None
depends_on = None


def upgrade() -> None:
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


def downgrade() -> None:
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
