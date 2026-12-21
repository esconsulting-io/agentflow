"""Build the memory scope index in a retry-safe stamped revision.

Revision ID: 0193a_memory_scope_index
Revises: 0193_memory_scope_partition
Create Date: 2026-08-17
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0193a_memory_scope_index"
down_revision = "0193_memory_scope_partition"
branch_labels = None
depends_on = None
backward_compatible = False

_INDEX_NAME = "idx_memories_owner_partition_kind"


def _drop_invalid_index() -> None:
    is_valid = op.get_bind().scalar(
        sa.text(
            "SELECT idx.indisvalid FROM pg_index AS idx "
            "JOIN pg_class AS relation ON relation.oid = idx.indexrelid "
            "JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace "
            "WHERE namespace.nspname = current_schema() AND relation.relname = :index_name"
        ),
        {"index_name": _INDEX_NAME},
    )
    if is_valid is not None and not bool(is_valid):
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX_NAME}"))


def upgrade() -> None:
    with op.get_context().autocommit_block():
        _drop_invalid_index()
        op.execute(
            sa.text(
                f"CREATE INDEX CONCURRENTLY IF NOT EXISTS {_INDEX_NAME} "
                "ON memories (owner_user_id, scope_partition_key, kind) WHERE deleted_at IS NULL"
            )
        )


def downgrade() -> None:
    with op.get_context().autocommit_block():
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_INDEX_NAME}"))
