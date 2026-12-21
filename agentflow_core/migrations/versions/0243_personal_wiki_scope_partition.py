"""Partition personal Wiki pages by the exact runtime scope.

Existing owner-only rows remain in an explicit unpartitioned namespace. The
runtime never falls back from a scoped partition to that namespace, so this
migration preserves legacy data without assigning it to an account or
location that cannot be proven from the row itself.

The replacement primary-key index is built concurrently before the brief
constraint swap. The server default remains in place so a pre-0243 writer can
only create quarantined rows while old and new binaries overlap.

Revision ID: 0243_personal_wiki_scope_partition
Revises: 0242_memory_embedding_provenance
Create Date: 2026-09-16
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0243_personal_wiki_scope_partition"
down_revision = "0242_memory_embedding_provenance"
branch_labels = None
depends_on = None
backward_compatible = False

UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY = "wiki:unpartitioned:v1"
UPGRADE_INDEX_NAME = "ux_wiki_pages_owner_partition_path_0243"
DOWNGRADE_INDEX_NAME = "ux_wiki_pages_owner_path_0243_downgrade"
UPGRADE_PRIMARY_KEY = "pk_wiki_pages_owner_partition_path"
LEGACY_PRIMARY_KEY = "pk_wiki_pages_owner_path"


def _column_exists(column_name: str) -> bool:
    return bool(
        op.get_bind().scalar(
            sa.text(
                "SELECT EXISTS ("
                "SELECT 1 FROM information_schema.columns "
                "WHERE table_schema = current_schema() AND table_name = 'wiki_pages' AND column_name = :column_name"
                ")"
            ),
            {"column_name": column_name},
        )
    )


def _constraint_exists(constraint_name: str) -> bool:
    return bool(
        op.get_bind().scalar(
            sa.text(
                "SELECT EXISTS ("
                "SELECT 1 FROM pg_constraint AS con "
                "JOIN pg_class AS relation ON relation.oid = con.conrelid "
                "JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace "
                "WHERE namespace.nspname = current_schema() "
                "AND relation.relname = 'wiki_pages' AND con.conname = :constraint_name"
                ")"
            ),
            {"constraint_name": constraint_name},
        )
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
    op.execute(
        sa.text(
            "ALTER TABLE wiki_pages ADD COLUMN IF NOT EXISTS scope_partition_key TEXT "
            f"NOT NULL DEFAULT '{UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY}'"
        )
    )
    if _constraint_exists(UPGRADE_PRIMARY_KEY):
        return
    with op.get_context().autocommit_block():
        _drop_invalid_index(UPGRADE_INDEX_NAME)
        op.execute(
            sa.text(
                f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {UPGRADE_INDEX_NAME} "
                "ON wiki_pages (owner_user_id, scope_partition_key, path)"
            )
        )
    if not _constraint_exists(LEGACY_PRIMARY_KEY):
        raise RuntimeError("Cannot install the scoped Wiki primary key: the legacy primary key is missing.")
    op.drop_constraint(LEGACY_PRIMARY_KEY, "wiki_pages", type_="primary")
    op.execute(
        sa.text(
            f"ALTER TABLE wiki_pages ADD CONSTRAINT {UPGRADE_PRIMARY_KEY} PRIMARY KEY USING INDEX {UPGRADE_INDEX_NAME}"
        )
    )


def downgrade() -> None:
    if not _column_exists("scope_partition_key"):
        if not _constraint_exists(LEGACY_PRIMARY_KEY):
            raise RuntimeError("Cannot confirm the legacy Wiki primary key after a partial downgrade.")
        return
    scoped_row_exists = op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM wiki_pages WHERE scope_partition_key <> :unpartitioned_scope_partition_key)"
        ),
        {"unpartitioned_scope_partition_key": UNPARTITIONED_WIKI_SCOPE_PARTITION_KEY},
    )
    if scoped_row_exists:
        raise RuntimeError("Cannot downgrade personal Wiki partitioning after scoped Wiki rows have been written.")
    duplicate = op.get_bind().scalar(
        sa.text("SELECT EXISTS (SELECT 1 FROM wiki_pages GROUP BY owner_user_id, path HAVING count(*) > 1)")
    )
    if duplicate:
        raise RuntimeError(
            "Cannot downgrade personal Wiki partitioning while the same owner/path exists in multiple partitions."
        )
    if not _constraint_exists(LEGACY_PRIMARY_KEY):
        if not _constraint_exists(UPGRADE_PRIMARY_KEY):
            raise RuntimeError("Cannot restore the legacy Wiki primary key: the scoped primary key is missing.")
        with op.get_context().autocommit_block():
            _drop_invalid_index(DOWNGRADE_INDEX_NAME)
            op.execute(
                sa.text(
                    f"CREATE UNIQUE INDEX CONCURRENTLY IF NOT EXISTS {DOWNGRADE_INDEX_NAME} "
                    "ON wiki_pages (owner_user_id, path)"
                )
            )
        op.drop_constraint(UPGRADE_PRIMARY_KEY, "wiki_pages", type_="primary")
        op.execute(
            sa.text(
                "ALTER TABLE wiki_pages "
                f"ADD CONSTRAINT {LEGACY_PRIMARY_KEY} "
                f"PRIMARY KEY USING INDEX {DOWNGRADE_INDEX_NAME}"
            )
        )
    op.execute(sa.text("ALTER TABLE wiki_pages DROP COLUMN IF EXISTS scope_partition_key"))
