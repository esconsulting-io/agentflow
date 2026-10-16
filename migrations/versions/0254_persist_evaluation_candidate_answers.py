"""Persist candidate answers with their evaluation attempts."""

from alembic import op
import sqlalchemy as sa

revision = "0254_persist_evaluation_candidate_answers"
down_revision = "0253_durable_evaluation_environment_sessions"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("evaluation_candidate_attempts", sa.Column("candidate_answer", sa.Text(), nullable=True))


def downgrade() -> None:
    bind = op.get_bind()
    stored_answers = bind.execute(
        sa.text("SELECT EXISTS (SELECT 1 FROM evaluation_candidate_attempts WHERE candidate_answer IS NOT NULL)")
    ).scalar_one()
    if stored_answers:
        raise RuntimeError("Cannot downgrade while persisted evaluation candidate answers would be lost")
    op.drop_column("evaluation_candidate_attempts", "candidate_answer")
