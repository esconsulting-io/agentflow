"""Planner statistics for the provider-attempt conversation key.

Revision ID: 0336_provider_attempt_conversation_statistics
Revises: 0335_prompt_block_available

``provider_attempt_conversation_idx`` is partial, so PostgreSQL keeps no statistics for its expression and estimates
every conversation lookup from defaults. Expression statistics give conversation spend reads (evaluation reports and
run lists) row estimates from the ledger's real distribution.
"""

from alembic import op
import sqlalchemy as sa

revision = "0336_provider_attempt_conversation_statistics"
down_revision = "0335_prompt_block_available"
branch_labels = None
depends_on = None
backward_compatible = True


def upgrade() -> None:
    op.execute(
        sa.text(
            "CREATE STATISTICS IF NOT EXISTS provider_attempt_conversation_stats "
            "ON ((evidence #>> '{dispatch_evidence,conversation_id}')) FROM provider_attempt_evidence"
        )
    )
    op.execute(sa.text("ANALYZE provider_attempt_evidence"))


def downgrade() -> None:
    op.execute(sa.text("DROP STATISTICS IF EXISTS provider_attempt_conversation_stats"))
