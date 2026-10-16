"""Preserve scenario identity and per-question environment in sets and run snapshots."""

from alembic import op
import sqlalchemy as sa

revision = "0268_evaluation_scenario_metadata"
down_revision = "0267_merge_evaluation_tenant_chat"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("evaluation_question_set_items", sa.Column("scenario_id", sa.String(255), nullable=True))
    op.add_column("evaluation_question_set_items", sa.Column("eval_environment", sa.String(255), nullable=True))
    op.add_column("evaluation_questions", sa.Column("scenario_id", sa.String(255), nullable=True))


def downgrade() -> None:
    op.drop_column("evaluation_questions", "scenario_id")
    op.drop_column("evaluation_question_set_items", "eval_environment")
    op.drop_column("evaluation_question_set_items", "scenario_id")
