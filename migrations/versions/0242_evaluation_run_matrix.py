"""Add durable evaluation run, question, and candidate-attempt records."""

from alembic import op
import sqlalchemy as sa

revision = "0242_evaluation_run_matrix"
down_revision = "0241_experiment_origin"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evaluation_runs",
        sa.Column("id", sa.String(length=255), nullable=False),
        sa.Column("owner_user_id", sa.String(length=255), nullable=False),
        sa.Column("status", sa.String(length=32), server_default="running", nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "status IN ('running', 'completed', 'failed')",
            name="check_evaluation_run_status",
        ),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "idx_evaluation_runs_owner_created",
        "evaluation_runs",
        ["owner_user_id", "created_at"],
    )

    op.create_table(
        "evaluation_questions",
        sa.Column("id", sa.String(length=255), nullable=False),
        sa.Column("run_id", sa.String(length=255), nullable=False),
        sa.Column("position", sa.Integer(), nullable=False),
        sa.Column("question", sa.Text(), nullable=False),
        sa.ForeignKeyConstraint(["run_id"], ["evaluation_runs.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("run_id", "position", name="uq_evaluation_questions_run_position"),
    )
    op.create_index(
        "idx_evaluation_questions_run",
        "evaluation_questions",
        ["run_id", "position"],
    )

    op.create_table(
        "evaluation_candidate_attempts",
        sa.Column("id", sa.String(length=255), nullable=False),
        sa.Column("question_id", sa.String(length=255), nullable=False),
        sa.Column("agent_id", sa.String(length=255), nullable=False),
        sa.Column("agent_position", sa.Integer(), nullable=False),
        sa.Column("attempt_number", sa.Integer(), server_default="1", nullable=False),
        sa.Column("conversation_id", sa.String(length=255), nullable=True),
        sa.Column("status", sa.String(length=32), server_default="pending", nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint("attempt_number >= 1", name="check_evaluation_attempt_number"),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed')",
            name="check_evaluation_attempt_status",
        ),
        sa.ForeignKeyConstraint(["question_id"], ["evaluation_questions.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["conversation_id"], ["conversations.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "question_id",
            "agent_id",
            "attempt_number",
            name="uq_evaluation_candidate_attempt_question_agent_number",
        ),
    )
    op.create_index(
        "idx_evaluation_candidate_attempts_question",
        "evaluation_candidate_attempts",
        ["question_id", "agent_position", "attempt_number"],
    )


def downgrade() -> None:
    bind = op.get_bind()
    existing_count = (
        bind.execute(
            sa.text(
                "SELECT COUNT(*) FROM evaluation_runs "
                "UNION ALL SELECT COUNT(*) FROM evaluation_questions "
                "UNION ALL SELECT COUNT(*) FROM evaluation_candidate_attempts"
            )
        )
        .scalars()
        .all()
    )
    if any(existing_count):
        raise RuntimeError(
            "Cannot remove evaluation run tables while evaluation records exist. "
            "Delete evaluation runs before downgrading."
        )

    op.drop_index("idx_evaluation_candidate_attempts_question", table_name="evaluation_candidate_attempts")
    op.drop_table("evaluation_candidate_attempts")
    op.drop_index("idx_evaluation_questions_run", table_name="evaluation_questions")
    op.drop_table("evaluation_questions")
    op.drop_index("idx_evaluation_runs_owner_created", table_name="evaluation_runs")
    op.drop_table("evaluation_runs")
