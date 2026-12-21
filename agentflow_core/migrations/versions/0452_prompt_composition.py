"""Derived prompt estimates live and expire with their source request snapshots."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0452_prompt_composition"
down_revision = "0451_usage_ledger_visibility"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.add_column("llm_request_snapshots", sa.Column("prompt_composition", postgresql.JSONB(), nullable=True))
    with op.get_context().autocommit_block():
        op.create_index(
            "llm_request_snapshots_composition_pending_idx",
            "llm_request_snapshots",
            ["created_at", "usage_event_key"],
            postgresql_where=sa.text("prompt_composition IS NULL"),
            postgresql_concurrently=True,
        )


def downgrade() -> None:
    op.drop_index("llm_request_snapshots_composition_pending_idx", table_name="llm_request_snapshots")
    op.drop_column("llm_request_snapshots", "prompt_composition")
