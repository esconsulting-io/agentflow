"""Add reusable evaluation question sets and link them to runs."""

from alembic import op
import sqlalchemy as sa

revision = "0247_evaluation_question_sets"
down_revision = "0246_evaluation_judge_attempts"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evaluation_question_sets",
        sa.Column("id", sa.String(length=255), nullable=False),
        sa.Column("owner_user_id", sa.String(length=255), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_evaluation_question_sets_owner_updated",
        "evaluation_question_sets",
        ["owner_user_id", "updated_at"],
    )

    op.create_table(
        "evaluation_question_set_items",
        sa.Column("id", sa.String(length=255), nullable=False),
        sa.Column("question_set_id", sa.String(length=255), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.Column("expected_answer", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(
            ["question_set_id"],
            ["evaluation_question_sets.id"],
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "question_set_id",
            "position",
            name="uq_evaluation_question_set_items_position",
        ),
    )
    op.add_column(
        "evaluation_runs",
        sa.Column("question_set_id", sa.String(length=255), nullable=True),
    )
    op.create_foreign_key(
        "fk_evaluation_runs_question_set",
        "evaluation_runs",
        "evaluation_question_sets",
        ["question_set_id"],
        ["id"],
        ondelete="SET NULL",
    )
    op.create_index(
        "idx_evaluation_runs_question_set",
        "evaluation_runs",
        ["question_set_id"],
    )


def downgrade() -> None:
    bind = op.get_bind()
    existing_count = (
        bind.execute(
            sa.text(
                "SELECT COUNT(*) FROM evaluation_question_sets "
                "UNION ALL SELECT COUNT(*) FROM evaluation_question_set_items"
            )
        )
        .scalars()
        .all()
    )
    if any(existing_count):
        raise RuntimeError(
            "Cannot remove evaluation question sets while question sets exist. Delete question sets before downgrading."
        )

    op.drop_index("idx_evaluation_runs_question_set", table_name="evaluation_runs")
    op.drop_constraint("fk_evaluation_runs_question_set", "evaluation_runs", type_="foreignkey")
    op.drop_column("evaluation_runs", "question_set_id")
    op.drop_table("evaluation_question_set_items")
    op.drop_index("idx_evaluation_question_sets_owner_updated", table_name="evaluation_question_sets")
    op.drop_table("evaluation_question_sets")
