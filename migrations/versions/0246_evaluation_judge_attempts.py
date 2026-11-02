"""Persist one structured judge attempt for each evaluation candidate."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0246_evaluation_judge_attempts"
down_revision = "0245_evaluation_candidate_model_uniqueness"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "evaluation_judge_attempts",
        sa.Column("id", sa.String(length=255), nullable=False),
        sa.Column("candidate_attempt_id", sa.String(length=255), nullable=False),
        sa.Column("judge_agent_id", sa.String(length=255), nullable=False),
        sa.Column("model_id", sa.String(length=255), nullable=False),
        sa.Column("attempt_number", sa.Integer(), server_default="1", nullable=False),
        sa.Column("conversation_id", sa.String(length=255), nullable=True),
        sa.Column("status", sa.String(length=32), server_default="pending", nullable=False),
        sa.Column("verdict", postgresql.JSONB(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.CheckConstraint(
            "attempt_number >= 1",
            name="check_evaluation_judge_attempt_number",
        ),
        sa.CheckConstraint(
            "status IN ('pending', 'running', 'completed', 'failed')",
            name="check_evaluation_judge_attempt_status",
        ),
        sa.ForeignKeyConstraint(
            ["candidate_attempt_id"],
            ["evaluation_candidate_attempts.id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["conversation_id"],
            ["conversations.id"],
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint(
            "candidate_attempt_id",
            "judge_agent_id",
            "model_id",
            "attempt_number",
            name="uq_evaluation_judge_attempt_candidate_agent_model_number",
        ),
    )
    op.create_index(
        "idx_evaluation_judge_attempts_candidate",
        "evaluation_judge_attempts",
        ["candidate_attempt_id", "attempt_number"],
    )


def downgrade() -> None:
    existing_count = op.get_bind().execute(sa.text("SELECT COUNT(*) FROM evaluation_judge_attempts")).scalar_one()
    if existing_count:
        raise RuntimeError(
            "Cannot remove evaluation judge attempts while evaluation records exist. "
            "Delete evaluation runs before downgrading."
        )

    op.drop_index("idx_evaluation_judge_attempts_candidate", table_name="evaluation_judge_attempts")
    op.drop_table("evaluation_judge_attempts")
