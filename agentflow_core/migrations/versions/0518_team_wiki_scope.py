"""Add the tenant ("team") wiki owner, recorded authors and full-text search to the wiki tables.

Expand only; the previous release keeps working on the upgraded schema:

- ``wiki_pages.owner_kind`` and ``wiki_page_versions.owner_kind`` (``'user'`` or ``'tenant'``) default to ``'user'``,
  so every existing row is a personal row without an ``UPDATE`` and a previous-release insert stays personal.
  ``owner_user_id`` keeps its name (the latest stable release maps it) and holds the owner id: the user's principal
  id, or the fixed sentinel ``tenant`` on team rows. Principal ids start with ``afp:``, so the two never collide.
- The ``wiki_pages`` primary key becomes ``(owner_kind, owner_user_id, scope_partition_key, path)``. Its unique
  index is built concurrently first, then swapped in, as 0243 did. The version indexes gain ``owner_kind`` first.
- ``author_kind`` / ``author_id`` / ``author_run_id`` on both tables record who wrote the content: a user, or a
  service principal with the run that wrote it. Rows written before this revision keep all three null (unknown).
- ``wiki_pages.search_tsvector`` is a stored generated ``tsvector`` over the path (weight A) and content (weight B)
  with a GIN index for ``websearch_to_tsquery`` search. Adding a stored generated column rewrites ``wiki_pages`` once;
  the table holds at most 64k characters per page and is not a per-request table.

The downgrade refuses while team rows exist, since the previous key cannot hold them apart from personal rows.

Revision ID: 0518_team_wiki_scope
Revises: 0517_pdf_vision_default
Create Date: 2026-12-26
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

from migrations.online_index_v1 import create_index_concurrently, drop_index_concurrently

revision = "0518_team_wiki_scope"
down_revision = "0517_pdf_vision_default"
branch_labels = None
depends_on = None
backward_compatible = True

OWNER_KIND_CHECK = "owner_kind IN ('user', 'tenant')"
AUTHOR_CHECK = (
    "(author_kind IS NULL AND author_id IS NULL AND author_run_id IS NULL) "
    "OR (author_kind IN ('user', 'service') AND author_id IS NOT NULL "
    "AND (author_kind = 'service' OR author_run_id IS NULL))"
)
SEARCH_TSVECTOR_SQL = (
    "setweight(to_tsvector('english', translate(path, '/._-', '    ')), 'A') "
    "|| setweight(to_tsvector('english', content), 'B')"
)

PAGE_PRIMARY_KEY = "pk_wiki_pages_kind_owner_partition_path"
PAGE_PRIMARY_KEY_INDEX = "ux_wiki_pages_kind_owner_partition_path_0518"
LEGACY_PAGE_PRIMARY_KEY = "pk_wiki_pages_owner_partition_path"
LEGACY_PAGE_PRIMARY_KEY_INDEX = "ux_wiki_pages_owner_partition_path_0518_downgrade"
SEARCH_INDEX = "idx_wiki_pages_search_tsvector"

VERSION_INDEXES = (
    (
        "idx_wiki_page_versions_kind_owner_partition_recorded",
        "CREATE INDEX CONCURRENTLY idx_wiki_page_versions_kind_owner_partition_recorded ON wiki_page_versions "
        "(owner_kind, owner_user_id, scope_partition_key, recorded_at DESC)",
    ),
    (
        "idx_wiki_page_versions_kind_owner_partition_path_recorded",
        "CREATE INDEX CONCURRENTLY idx_wiki_page_versions_kind_owner_partition_path_recorded ON wiki_page_versions "
        "(owner_kind, owner_user_id, scope_partition_key, path, recorded_at DESC)",
    ),
)
LEGACY_VERSION_INDEXES = (
    (
        "idx_wiki_page_versions_owner_partition_recorded",
        "CREATE INDEX CONCURRENTLY idx_wiki_page_versions_owner_partition_recorded ON wiki_page_versions "
        "(owner_user_id, scope_partition_key, recorded_at DESC)",
    ),
    (
        "idx_wiki_page_versions_owner_partition_path_recorded",
        "CREATE INDEX CONCURRENTLY idx_wiki_page_versions_owner_partition_path_recorded ON wiki_page_versions "
        "(owner_user_id, scope_partition_key, path, recorded_at DESC)",
    ),
)


def _constraint_exists(table: str, name: str) -> bool:
    return bool(
        op.get_bind().scalar(
            sa.text(
                "SELECT EXISTS (SELECT 1 FROM pg_constraint AS con "
                "JOIN pg_class AS relation ON relation.oid = con.conrelid "
                "JOIN pg_namespace AS namespace ON namespace.oid = relation.relnamespace "
                "WHERE namespace.nspname = current_schema() AND relation.relname = :table AND con.conname = :name)"
            ),
            {"table": table, "name": name},
        )
    )


def _swap_page_primary_key(*, drop: str, add: str, using_index: str) -> None:
    if not _constraint_exists("wiki_pages", drop):
        raise RuntimeError(f"Cannot swap the wiki_pages primary key: {drop} is missing.")
    op.drop_constraint(drop, "wiki_pages", type_="primary")
    op.execute(sa.text(f"ALTER TABLE wiki_pages ADD CONSTRAINT {add} PRIMARY KEY USING INDEX {using_index}"))


def upgrade() -> None:
    for table in ("wiki_pages", "wiki_page_versions"):
        op.add_column(table, sa.Column("owner_kind", sa.Text(), nullable=False, server_default=sa.text("'user'::text")))
        op.create_check_constraint(f"ck_{table}_owner_kind", table, OWNER_KIND_CHECK)
        op.add_column(table, sa.Column("author_kind", sa.Text(), nullable=True))
        op.add_column(table, sa.Column("author_id", sa.String(length=255), nullable=True))
        op.add_column(table, sa.Column("author_run_id", sa.String(length=255), nullable=True))
        op.create_check_constraint(f"ck_{table}_author", table, AUTHOR_CHECK)
    op.execute(
        sa.text(
            "ALTER TABLE wiki_pages ADD COLUMN search_tsvector tsvector "
            f"GENERATED ALWAYS AS ({SEARCH_TSVECTOR_SQL}) STORED"
        )
    )

    create_index_concurrently(
        PAGE_PRIMARY_KEY_INDEX,
        f"CREATE UNIQUE INDEX CONCURRENTLY {PAGE_PRIMARY_KEY_INDEX} ON wiki_pages "
        "(owner_kind, owner_user_id, scope_partition_key, path)",
    )
    _swap_page_primary_key(drop=LEGACY_PAGE_PRIMARY_KEY, add=PAGE_PRIMARY_KEY, using_index=PAGE_PRIMARY_KEY_INDEX)
    create_index_concurrently(
        SEARCH_INDEX, f"CREATE INDEX CONCURRENTLY {SEARCH_INDEX} ON wiki_pages USING gin (search_tsvector)"
    )
    for name, statement in VERSION_INDEXES:
        create_index_concurrently(name, statement)
    for name, _statement in LEGACY_VERSION_INDEXES:
        drop_index_concurrently(name)


def downgrade() -> None:
    team_row_exists = op.get_bind().scalar(
        sa.text(
            "SELECT EXISTS (SELECT 1 FROM wiki_pages WHERE owner_kind <> 'user') "
            "OR EXISTS (SELECT 1 FROM wiki_page_versions WHERE owner_kind <> 'user')"
        )
    )
    if team_row_exists:
        raise RuntimeError("Cannot downgrade the team wiki scope after team wiki rows have been written.")

    for name, statement in LEGACY_VERSION_INDEXES:
        create_index_concurrently(name, statement)
    for name, _statement in VERSION_INDEXES:
        drop_index_concurrently(name)
    drop_index_concurrently(SEARCH_INDEX)
    create_index_concurrently(
        LEGACY_PAGE_PRIMARY_KEY_INDEX,
        f"CREATE UNIQUE INDEX CONCURRENTLY {LEGACY_PAGE_PRIMARY_KEY_INDEX} ON wiki_pages "
        "(owner_user_id, scope_partition_key, path)",
    )
    _swap_page_primary_key(
        drop=PAGE_PRIMARY_KEY, add=LEGACY_PAGE_PRIMARY_KEY, using_index=LEGACY_PAGE_PRIMARY_KEY_INDEX
    )
    op.drop_column("wiki_pages", "search_tsvector")
    for table in ("wiki_page_versions", "wiki_pages"):
        op.drop_constraint(f"ck_{table}_author", table, type_="check")
        op.drop_column(table, "author_run_id")
        op.drop_column(table, "author_id")
        op.drop_column(table, "author_kind")
        op.drop_constraint(f"ck_{table}_owner_kind", table, type_="check")
        op.drop_column(table, "owner_kind")
