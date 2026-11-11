"""Partial index for get_pending_injections lookups.

Revision ID: 0020_injection_lookup_idx
Revises: 0019_merge_0018_heads
Create Date: 2026-04-15

``ConversationService.get_pending_injections`` runs every sub-agent turn
to pick up user-injected parts scoped to the parent call. The query
filters on ``conversation_id``, ``parent_call_id``, ``part_type='user'``,
and ``extra_metadata->>'injected' = 'true'``. Without a partial index,
Postgres has to scan candidate rows under the existing
``idx_cp_parent_call_id`` and re-evaluate the JSONB attribute for each.

Injected parts are rare relative to the rest of conversation_parts, so a
partial index keyed by (conversation_id, parent_call_id) and gated on the
JSONB filter is small and lets the planner serve the query as a direct
index scan with no post-filter.

Uses CONCURRENTLY so existing tenants can run this migration without
blocking conversation_parts writes.
"""

from alembic import op
import sqlalchemy as sa

revision = "0020_injection_lookup_idx"
down_revision = "0019_merge_0018_heads"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # ``CREATE INDEX CONCURRENTLY`` cannot run inside a transaction, so we
    # exit Alembic's transactional wrapper for this statement.
    with op.get_context().autocommit_block():
        op.execute(
            sa.text(
                """
                CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_cp_injection_lookup
                ON conversation_parts (conversation_id, parent_call_id)
                WHERE part_type = 'user'
                  AND extra_metadata->>'injected' = 'true';
                """
            )
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS idx_cp_injection_lookup;"))
