"""Link a development dataset to its independently stored test questions."""

from alembic import op
import sqlalchemy as sa

revision = "0520_eval_holdout"
down_revision = "0519_assignment_approval"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("evaluation_question_sets", sa.Column("holdout_set_id", sa.String(255)))
    op.create_unique_constraint("uq_eval_holdout", "evaluation_question_sets", ["holdout_set_id"])
    op.create_foreign_key(
        "fk_eval_holdout",
        "evaluation_question_sets",
        "evaluation_question_sets",
        ["holdout_set_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    op.drop_column("evaluation_question_sets", "holdout_set_id")
