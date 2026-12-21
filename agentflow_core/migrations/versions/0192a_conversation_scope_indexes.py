"""Replace conversation origin uniqueness with scoped, retry-safe indexes.

Revision ID: 0192a_conversation_scope_indexes
Revises: 0192_conversation_scope_partition
Create Date: 2026-08-17
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0192a_conversation_scope_indexes"
down_revision = "0192_conversation_scope_partition"
branch_labels = None
depends_on = None
backward_compatible = False

_FINAL_ORIGIN_INDEX = "ix_conversations_owner_origin_origin_id"
_SCOPED_STAGING_INDEX = "ix_conversations_owner_origin_origin_id_scoped"
_LEGACY_STAGING_INDEX = "ix_conversations_owner_origin_origin_id_legacy"


def _index_definition(index_name: str) -> str | None:
    return op.get_bind().scalar(
        sa.text(
            "SELECT indexdef FROM pg_indexes "
            "WHERE schemaname = current_schema() AND tablename = 'conversations' AND indexname = :index_name"
        ),
        {"index_name": index_name},
    )


def _is_scoped(index_definition: str | None) -> bool:
    return index_definition is not None and "scope_partition_key" in index_definition.lower()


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
        _drop_invalid_index("idx_conversations_scope_partition_key")
        op.execute(
            sa.text(
                "CREATE INDEX CONCURRENTLY IF NOT EXISTS idx_conversations_scope_partition_key "
                "ON conversations (scope_partition_key) WHERE scope_partition_key IS NOT NULL"
            )
        )
        if _is_scoped(_index_definition(_FINAL_ORIGIN_INDEX)):
            return
        _drop_invalid_index(_SCOPED_STAGING_INDEX)
        op.execute(
            sa.text(
                f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {_SCOPED_STAGING_INDEX} "
                "ON conversations (owner_user_id, origin_type, origin_id, coalesce(scope_partition_key, '')) "
                "WHERE origin_id IS NOT NULL"
            )
        )
        op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_FINAL_ORIGIN_INDEX}"))
        op.execute(sa.text(f"ALTER INDEX {_SCOPED_STAGING_INDEX} RENAME TO {_FINAL_ORIGIN_INDEX}"))


def downgrade() -> None:
    duplicate_count = op.get_bind().scalar(
        sa.text(
            "SELECT COUNT(*) FROM ("
            "SELECT owner_user_id, origin_type, origin_id FROM conversations "
            "WHERE owner_user_id IS NOT NULL AND origin_type IS NOT NULL AND origin_id IS NOT NULL "
            "GROUP BY owner_user_id, origin_type, origin_id HAVING COUNT(*) > 1"
            ") AS scoped_duplicates"
        )
    )
    if int(duplicate_count or 0) > 0:
        raise RuntimeError(
            "0192a_conversation_scope_indexes is irreversible while scoped duplicate conversations exist"
        )

    with op.get_context().autocommit_block():
        if _is_scoped(_index_definition(_FINAL_ORIGIN_INDEX)) or _index_definition(_FINAL_ORIGIN_INDEX) is None:
            _drop_invalid_index(_LEGACY_STAGING_INDEX)
            op.execute(
                sa.text(
                    f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {_LEGACY_STAGING_INDEX} "
                    "ON conversations (owner_user_id, origin_type, origin_id) WHERE origin_id IS NOT NULL"
                )
            )
            op.execute(sa.text(f"DROP INDEX CONCURRENTLY IF EXISTS {_FINAL_ORIGIN_INDEX}"))
            op.execute(sa.text(f"ALTER INDEX {_LEGACY_STAGING_INDEX} RENAME TO {_FINAL_ORIGIN_INDEX}"))
        op.execute(sa.text("DROP INDEX CONCURRENTLY IF EXISTS idx_conversations_scope_partition_key"))
