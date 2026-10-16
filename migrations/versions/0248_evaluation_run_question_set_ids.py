"""Allow one evaluation run to combine multiple reusable question sets."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0248_evaluation_run_question_set_ids"
down_revision = "0247_evaluation_question_sets"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "evaluation_runs",
        sa.Column("question_set_ids", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")),
    )
    op.execute(
        sa.text(
            "UPDATE evaluation_runs "
            "SET question_set_ids = jsonb_build_array(question_set_id) "
            "WHERE question_set_id IS NOT NULL"
        )
    )
    op.alter_column("evaluation_runs", "question_set_ids", server_default=None)
    op.drop_index("idx_evaluation_runs_question_set", table_name="evaluation_runs")
    op.drop_constraint("fk_evaluation_runs_question_set", "evaluation_runs", type_="foreignkey")
    op.drop_column("evaluation_runs", "question_set_id")


def downgrade() -> None:
    bind = op.get_bind()
    if bind.execute(
        sa.text("SELECT COUNT(*) FROM evaluation_runs WHERE jsonb_array_length(question_set_ids) > 1")
    ).scalar_one():
        raise RuntimeError("Cannot restore one question set per run while multi-set evaluation runs exist.")

    op.add_column("evaluation_runs", sa.Column("question_set_id", sa.String(length=255), nullable=True))
    op.execute(
        sa.text(
            "UPDATE evaluation_runs "
            "SET question_set_id = question_set_ids->>0 "
            "WHERE jsonb_array_length(question_set_ids) = 1 "
            "AND EXISTS (SELECT 1 FROM evaluation_question_sets "
            "WHERE evaluation_question_sets.id = (evaluation_runs.question_set_ids->>0))"
        )
    )
    op.create_foreign_key(
        "fk_evaluation_runs_question_set",
        "evaluation_runs",
        "evaluation_question_sets",
        ["question_set_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index("idx_evaluation_runs_question_set", "evaluation_runs", ["question_set_id"])
    op.drop_column("evaluation_runs", "question_set_ids")
