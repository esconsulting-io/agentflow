"""Index retained provider attempts by the conversation they were dispatched for.

Revision ID: 0257_provider_attempt_conversation_index
Revises: 0256_backfill_evaluation_candidate_answers
"""

from alembic import op
import sqlalchemy as sa

revision = "0257_provider_attempt_conversation_index"
down_revision = "0256_backfill_evaluation_candidate_answers"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(
            sa.text("""
            CREATE INDEX CONCURRENTLY IF NOT EXISTS provider_attempt_conversation_idx
            ON provider_attempt_evidence ((evidence #>> '{dispatch_evidence,conversation_id}'))
            WHERE evidence #>> '{dispatch_evidence,conversation_id}' IS NOT NULL
        """)
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS provider_attempt_conversation_idx"))
