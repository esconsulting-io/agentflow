"""Index pending root-wake intents by conversation for stream liveness.

Revision ID: 0308_pending_root_wake_indexes
Revises: 0307_evaluation_lab_configurations
Create Date: 2026-11-02
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0308_pending_root_wake_indexes"
down_revision = "0307_evaluation_lab_configurations"
branch_labels = None
depends_on = None
backward_compatible = False

_INDEXES = {
    "idx_batch_jobs_pending_root_wake": (
        "ON batch_jobs ((metadata->'config'->>'conversation_id')) "
        "WHERE status IN ('queued', 'processing') "
        "AND metadata->>'operation' IN ('background_completion_follow_up', 'child_message_wake')"
    ),
    "idx_persistence_outbox_pending_root_wake": (
        "ON persistence_outbox ((payload->>'conversation_id')) "
        "WHERE handler IN ('trigger_background_follow_up', 'trigger_child_message_wake') "
        "AND next_retry_at < 'infinity'::timestamptz"
    ),
}


def _drop_invalid_index(index_name: str) -> None:
    is_valid = op.get_bind().scalar(
        sa.text(
            "SELECT idx.indisvalid FROM pg_index AS idx "
            "JOIN pg_class AS relation ON relation.oid = idx.indexrelid "
            "JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace "
            "WHERE namespace.nspname = current_schema() AND relation.relname = :index_name"
        ),
        {"index_name": index_name},
    )
    if is_valid is not None and not bool(is_valid):
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}"))


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for index_name, definition in _INDEXES.items():
            _drop_invalid_index(index_name)
            op.execute(sa.text(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {index_name} {definition}"))


def downgrade() -> None:
    with op.get_context().autocommit_block():
        for index_name in _INDEXES:
            op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {index_name}"))
