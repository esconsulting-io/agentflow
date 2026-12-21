"""Durable home for non-blocking ask_question requests.

Revision ID: 0285_nonblocking_questions
Revises: 0284_gemini_flash_lite_sampling
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0285_nonblocking_questions"
down_revision = "0284_gemini_flash_lite_sampling"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.create_table(
        "nonblocking_questions",
        sa.Column("id", sa.String(255), primary_key=True),
        sa.Column(
            "conversation_id",
            sa.String(255),
            sa.ForeignKey("conversations.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("user_id", sa.String(255), nullable=False),
        sa.Column("call_id", sa.String(255), nullable=False),
        sa.Column("root_call_id", sa.String(255), nullable=False),
        sa.Column("questions", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False, server_default="pending"),
        sa.Column("answers", postgresql.JSONB(), nullable=True),
        sa.Column("responder", sa.String(255), nullable=True),
        sa.Column("answer_part_id", sa.String(255), nullable=True),
        sa.Column("delivered_root_call_id", sa.String(255), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False, server_default=sa.func.now()),
        sa.Column("answered_at", sa.DateTime(), nullable=True),
        sa.CheckConstraint("status IN ('pending', 'answered')", name="check_nonblocking_question_status"),
        sa.CheckConstraint("jsonb_typeof(questions) = 'array'", name="check_nonblocking_question_questions_array"),
        sa.CheckConstraint(
            "(status = 'pending' AND answers IS NULL AND responder IS NULL AND answer_part_id IS NULL "
            "AND answered_at IS NULL AND delivered_root_call_id IS NULL) OR "
            "(status = 'answered' AND jsonb_typeof(answers) = 'object' AND responder IS NOT NULL "
            "AND answer_part_id IS NOT NULL AND answered_at IS NOT NULL)",
            name="check_nonblocking_question_answer_complete",
        ),
    )
    op.create_index("idx_nonblocking_questions_conversation", "nonblocking_questions", ["conversation_id"])
    op.create_index(
        "idx_nonblocking_questions_answer_part",
        "nonblocking_questions",
        ["answer_part_id"],
        unique=True,
    )


def downgrade() -> None:
    op.drop_index("idx_nonblocking_questions_answer_part", table_name="nonblocking_questions")
    op.drop_index("idx_nonblocking_questions_conversation", table_name="nonblocking_questions")
    op.drop_table("nonblocking_questions")
