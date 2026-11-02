"""Save per-question tool responses and immutable run snapshots."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0270_evaluation_tool_mocks"
down_revision = "0269_evaluation_lab_configurations"
branch_labels = None
depends_on = None


def upgrade() -> None:
    for table in ("evaluation_question_set_items", "evaluation_questions"):
        op.add_column(
            table, sa.Column("tool_mocks", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb"))
        )


def downgrade() -> None:
    for table in ("evaluation_question_set_items", "evaluation_questions"):
        if (
            op.get_bind()
            .execute(sa.text(f"SELECT EXISTS (SELECT 1 FROM {table} WHERE tool_mocks <> '[]'::jsonb)"))
            .scalar_one()
        ):
            raise RuntimeError("Saved tool mocks must be preserved; downgrade is unavailable")
    for table in ("evaluation_questions", "evaluation_question_set_items"):
        op.drop_column(table, "tool_mocks")
