"""Persist candidate reasoning configuration."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0255_evaluation_candidate_reasoning"
down_revision = "0254_persist_evaluation_candidate_answers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "evaluation_candidate_attempts",
        sa.Column(
            "reasoning",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text('\'{"mode": "omitted"}\'::jsonb'),
        ),
    )


def downgrade() -> None:
    bind = op.get_bind()
    configured = bind.execute(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM evaluation_candidate_attempts "
            'WHERE reasoning <> \'{"mode": "omitted"}\'::jsonb)'
        )
    ).scalar_one()
    if configured:
        raise RuntimeError("Cannot downgrade while candidate reasoning configuration would be lost")
    op.drop_column("evaluation_candidate_attempts", "reasoning")
