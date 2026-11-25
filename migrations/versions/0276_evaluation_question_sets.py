"""Reusable evaluation question sets and their eval-environment binding.

Revision ID: 0276_evaluation_question_sets
Revises: 0275_evaluation_runs

Consolidates the evaluation stack's step migrations (0247, 0248, 0249 on the
#1843 branch) into one revision on the integration chain; each step body is kept verbatim below.
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0276_evaluation_question_sets"
down_revision = "0275_evaluation_runs"
branch_labels = None
depends_on = None
backward_compatible = False


# --- step: 0247_evaluation_question_sets ---


def _upgrade_evaluation_question_sets() -> None:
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


def _downgrade_evaluation_question_sets() -> None:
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


# --- step: 0248_evaluation_run_question_set_ids ---


def _upgrade_evaluation_run_question_set_ids() -> None:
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


def _downgrade_evaluation_run_question_set_ids() -> None:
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


# --- step: 0249_evaluation_question_eval_environment ---


def _upgrade_evaluation_question_eval_environment() -> None:
    op.add_column(
        "evaluation_question_sets",
        sa.Column("eval_environment", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "evaluation_questions",
        sa.Column("eval_environment", sa.String(length=255), nullable=True),
    )


def _downgrade_evaluation_question_eval_environment() -> None:
    op.drop_column("evaluation_questions", "eval_environment")
    op.drop_column("evaluation_question_sets", "eval_environment")


def upgrade() -> None:
    _upgrade_evaluation_question_sets()
    _upgrade_evaluation_run_question_set_ids()
    _upgrade_evaluation_question_eval_environment()


def downgrade() -> None:
    _downgrade_evaluation_question_eval_environment()
    _downgrade_evaluation_run_question_set_ids()
    _downgrade_evaluation_question_sets()
