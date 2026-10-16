"""Identify an evaluation candidate by its model and exact reasoning configuration.

One run may compare reasoning shapes of the same model, so two candidates of a
question may share a model and differ only in reasoning.
"""

from alembic import op

revision = "0260_evaluation_candidate_reasoning_identity"
down_revision = "0257_merge_evaluation_main"
branch_labels = None
depends_on = None


def upgrade() -> None:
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


def downgrade() -> None:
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
