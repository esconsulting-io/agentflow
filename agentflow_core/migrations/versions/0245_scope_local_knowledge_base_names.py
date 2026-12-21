"""Make knowledge-base names unique within immutable owner scope.

Revision ID: 0245_scope_local_knowledge_base_names
Revises: 0244_maintenance_claim_scope_partition
Create Date: 2026-09-16
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0245_scope_local_knowledge_base_names"
down_revision = "0244_maintenance_claim_scope_partition"
branch_labels = None
depends_on = None
backward_compatible = False

_SCOPED_NAME_INDEXES = (
    "uq_knowledge_bases_scoped_name",
    "uq_knowledge_bases_legacy_name",
    "uq_kb_creation_operations_active_scoped_name",
    "uq_kb_creation_operations_active_legacy_name",
)
_LEGACY_NAME_INDEXES = (
    "uq_knowledge_bases_name_restore",
    "uq_kb_creation_operations_active_name",
)


def _drop_invalid_indexes(index_names: tuple[str, ...]) -> None:
    """Remove remnants left by an interrupted concurrent index build."""
    invalid_names = set(
        op.get_bind()
        .execute(
            sa.text(
                "SELECT index_class.relname "
                "FROM pg_index index_state "
                "JOIN pg_class index_class ON index_class.oid = index_state.indexrelid "
                "WHERE index_class.relname = ANY(CAST(:index_names AS text[])) "
                "AND index_state.indisvalid = false"
            ),
            {"index_names": list(index_names)},
        )
        .scalars()
    )
    if not invalid_names:
        return
    with op.get_context().autocommit_block():
        for index_name in index_names:
            if index_name in invalid_names:
                op.execute(sa.text(f'DROP INDEX CONCURRENTLY IF EXISTS "{index_name}"'))


def _assert_scoped_name_indexes_valid() -> None:
    valid_names = set(
        op.get_bind()
        .execute(
            sa.text(
                "SELECT index_class.relname "
                "FROM pg_index index_state "
                "JOIN pg_class index_class ON index_class.oid = index_state.indexrelid "
                "WHERE index_class.relname = ANY(CAST(:index_names AS text[])) "
                "AND index_state.indisvalid = true"
            ),
            {"index_names": list(_SCOPED_NAME_INDEXES)},
        )
        .scalars()
    )
    missing = sorted(set(_SCOPED_NAME_INDEXES) - valid_names)
    if missing:
        raise RuntimeError(f"scoped knowledge-base name indexes are missing or invalid: {', '.join(missing)}")


def upgrade() -> None:
    # Existing global uniqueness guarantees these narrower indexes can be
    # created without a duplicate-data cleanup. Build them first so dropping
    # the old constraints never opens a write race.
    _drop_invalid_indexes(_SCOPED_NAME_INDEXES)
    with op.get_context().autocommit_block():
        op.execute(
            "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS uq_knowledge_bases_scoped_name "
            "ON knowledge_bases (owner_provider, owner_scope_type, owner_scope_id, name) "
            "WHERE owner_provider IS NOT NULL"
        )
        op.execute(
            "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS uq_knowledge_bases_legacy_name "
            "ON knowledge_bases (name) WHERE owner_provider IS NULL"
        )
        op.execute(
            "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "
            "uq_kb_creation_operations_active_scoped_name "
            "ON kb_creation_operations "
            "(tenant_id, owner_provider, owner_scope_type, owner_scope_id, normalized_name) "
            "WHERE owner_provider IS NOT NULL AND dismissed_at IS NULL "
            "AND status NOT IN ('ready', 'expired')"
        )
        op.execute(
            "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "
            "uq_kb_creation_operations_active_legacy_name "
            "ON kb_creation_operations (tenant_id, normalized_name) "
            "WHERE owner_provider IS NULL AND dismissed_at IS NULL "
            "AND status NOT IN ('ready', 'expired')"
        )

    _assert_scoped_name_indexes_valid()

    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE knowledge_bases DROP CONSTRAINT IF EXISTS uq_knowledge_bases_name")
    op.execute("SET LOCAL lock_timeout = DEFAULT")

    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_knowledge_bases_name")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS uq_kb_creation_operations_active_name")


def downgrade() -> None:
    duplicate_kb_names = op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM knowledge_bases GROUP BY name HAVING count(*) > 1)")
    )
    duplicate_active_operation_names = op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS ("
            "SELECT 1 FROM kb_creation_operations "
            "WHERE dismissed_at IS NULL AND status NOT IN ('ready', 'expired') "
            "GROUP BY tenant_id, normalized_name HAVING count(*) > 1"
            ")"
        )
    )
    if duplicate_kb_names or duplicate_active_operation_names:
        raise RuntimeError(
            "cannot restore tenant-global knowledge-base name uniqueness while scope-local duplicates exist"
        )

    global_name_constraint_exists = bool(
        op.get_bind().scalar(
            sa.text(
                "SELECT EXISTS ("
                "SELECT 1 FROM pg_constraint constraint_state "
                "JOIN pg_class table_state ON table_state.oid = constraint_state.conrelid "
                "WHERE table_state.relname = 'knowledge_bases' "
                "AND constraint_state.conname = 'uq_knowledge_bases_name'"
                ")"
            )
        )
    )

    _drop_invalid_indexes(_LEGACY_NAME_INDEXES)
    with op.get_context().autocommit_block():
        if global_name_constraint_exists:
            op.execute("DROP INDEX CONCURRENTLY IF EXISTS uq_knowledge_bases_name_restore")
        else:
            op.execute(
                "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS "
                "uq_knowledge_bases_name_restore ON knowledge_bases (name)"
            )
        op.execute(
            "CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS uq_kb_creation_operations_active_name "
            "ON kb_creation_operations (tenant_id, normalized_name) "
            "WHERE dismissed_at IS NULL AND status NOT IN ('ready', 'expired')"
        )

    if not global_name_constraint_exists:
        op.execute("SET LOCAL lock_timeout = '5s'")
        op.execute(
            "ALTER TABLE knowledge_bases ADD CONSTRAINT uq_knowledge_bases_name "
            "UNIQUE USING INDEX uq_knowledge_bases_name_restore"
        )
        op.execute("SET LOCAL lock_timeout = DEFAULT")

    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS uq_knowledge_bases_scoped_name")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS uq_knowledge_bases_legacy_name")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS uq_kb_creation_operations_active_scoped_name")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS uq_kb_creation_operations_active_legacy_name")
