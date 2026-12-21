"""Index background jobs by the invocation that dispatched them for manager waits.

Revision ID: 0309_delegated_children_index
Revises: 0308_pending_root_wake_indexes
Create Date: 2026-11-02
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0309_delegated_children_index"
down_revision = "0308_pending_root_wake_indexes"
branch_labels = None
depends_on = None
backward_compatible = False

_INDEX_NAME = "idx_batch_jobs_delegated_children"
_INDEX_DEFINITION = (
    "ON batch_jobs ((metadata->'config'->>'conversation_id'), (metadata->'config'->>'parent_call_id')) "
    "WHERE metadata->>'operation' IN ('sub_agent_async', 'tool_async')"
)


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
        _drop_invalid_index(_INDEX_NAME)
        op.execute(sa.text(f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX_NAME} {_INDEX_DEFINITION}"))


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX_NAME}"))
