"""Migration 0518 adds the team wiki owner, recorded authors and full-text search without touching personal pages.

Every personal page, history entry and trash entry a previous release stored keeps its exact bytes and its owner,
becomes a ``user`` page with no recorded author, and is found by full-text search. The downgrade refuses to drop team
rows and otherwise restores the previous schema with the same rows.
"""

from __future__ import annotations

from alembic import command
import pytest
import sqlalchemy as sa

from agentflow_core.database.migration_models import WikiPage, WikiPageVersion

pytestmark = [pytest.mark.integration, pytest.mark.database]

_BEFORE = "0517_pdf_vision_default"
_REVISION = "0518_team_wiki_scope"

_PAGES = sa.text(
    "SELECT owner_user_id, scope_partition_key, path, content, created_at, updated_at FROM wiki_pages "
    "ORDER BY owner_user_id, scope_partition_key, path"
)
_VERSIONS = sa.text(
    "SELECT id, owner_user_id, scope_partition_key, path, content, created_at, updated_at, op, recorded_at, agent_id "
    "FROM wiki_page_versions ORDER BY id"
)


def _seed(connection: sa.Connection) -> None:
    connection.execute(
        sa.text(
            """
            INSERT INTO wiki_pages (owner_user_id, scope_partition_key, path, content, created_at, updated_at) VALUES
              ('afp:v1:alice', 'wiki:unpartitioned:v1', 'projects/acme-corp.md', E'Renewal pricing\\nOwner: Dana',
               '2026-11-01T09:00:00Z', '2026-11-02T09:00:00Z'),
              ('afp:v1:alice', 'scope:hq:v1:abc', 'projects/acme-corp.md', 'HQ copy',
               '2026-11-03T09:00:00Z', '2026-11-03T09:00:00Z'),
              ('afp:v1:bob', 'wiki:unpartitioned:v1', 'index.md', 'Bob', '2026-11-04T09:00:00Z', '2026-11-04T09:00:00Z')
            """
        )
    )
    connection.execute(
        sa.text(
            """
            INSERT INTO wiki_page_versions (id, owner_user_id, scope_partition_key, path, content, created_at,
                                            updated_at, op, recorded_at, agent_id) VALUES
              ('00000000-0000-4000-8000-000000000001', 'afp:v1:alice', 'wiki:unpartitioned:v1',
               'projects/acme-corp.md', 'Old pricing', '2026-11-01T09:00:00Z', '2026-11-01T09:00:00Z', 'edited',
               '2026-11-02T09:00:00Z', 'assistant'),
              ('00000000-0000-4000-8000-000000000002', 'afp:v1:bob', 'wiki:unpartitioned:v1', 'trash.md', 'Gone',
               '2026-11-01T09:00:00Z', '2026-11-01T09:00:00Z', 'deleted', '2026-11-05T09:00:00Z', NULL)
            """
        )
    )


def _schema(connection: sa.Connection, table: str) -> tuple[set[str], set[str], set[str]]:
    columns = {
        row[0]
        for row in connection.execute(
            sa.text("SELECT column_name FROM information_schema.columns WHERE table_name = :t"), {"t": table}
        )
    }
    indexes = {
        row[0]
        for row in connection.execute(sa.text("SELECT indexname FROM pg_indexes WHERE tablename = :t"), {"t": table})
    }
    checks = {
        row[0]
        for row in connection.execute(
            sa.text("SELECT conname FROM pg_constraint WHERE conrelid = to_regclass(:t) AND contype = 'c'"),
            {"t": table},
        )
    }
    return columns, indexes, checks


def _model_schema(model: type, primary_key: str) -> tuple[set[str], set[str], set[str]]:
    table = model.__table__
    checks = {c.name for c in table.constraints if isinstance(c, sa.CheckConstraint)}
    return set(table.columns.keys()), {index.name for index in table.indexes} | {primary_key}, checks


def test_upgrade_keeps_personal_pages_and_downgrade_restores_them(database_at) -> None:
    with database_at(_BEFORE) as (config, engine):
        with engine.begin() as connection:
            _seed(connection)
            pages, versions = connection.execute(_PAGES).all(), connection.execute(_VERSIONS).all()
            legacy = {table: _schema(connection, table) for table in ("wiki_pages", "wiki_page_versions")}

        command.upgrade(config, _REVISION)
        with engine.connect() as connection:
            assert connection.execute(_PAGES).all() == pages
            assert connection.execute(_VERSIONS).all() == versions
            for table in ("wiki_pages", "wiki_page_versions"):
                assert connection.execute(
                    sa.text(f"SELECT DISTINCT owner_kind, author_kind, author_id, author_run_id FROM {table}")  # noqa: S608
                ).all() == [("user", None, None, None)]
            assert _schema(connection, "wiki_pages") == _model_schema(
                WikiPage, "pk_wiki_pages_kind_owner_partition_path"
            )
            assert _schema(connection, "wiki_page_versions") == _model_schema(
                WikiPageVersion, "wiki_page_versions_pkey"
            )
            # Existing pages are indexed for search, with path separators read as word breaks.
            found = connection.execute(
                sa.text(
                    "SELECT owner_user_id, scope_partition_key FROM wiki_pages "
                    "WHERE search_tsvector @@ websearch_to_tsquery('english', 'acme pricing') ORDER BY 2"
                )
            ).all()
            assert found == [("afp:v1:alice", "wiki:unpartitioned:v1")]

        with engine.begin() as connection:
            connection.execute(
                sa.text(
                    "INSERT INTO wiki_pages (owner_kind, owner_user_id, scope_partition_key, path, content) "
                    "VALUES ('tenant', 'tenant', 'wiki:unpartitioned:v1', 'index.md', 'Team')"
                )
            )
        with pytest.raises(RuntimeError, match="team wiki rows"):
            command.downgrade(config, _BEFORE)
        with engine.begin() as connection:
            connection.execute(sa.text("DELETE FROM wiki_pages WHERE owner_kind = 'tenant'"))

        command.downgrade(config, _BEFORE)
        with engine.connect() as connection:
            assert connection.execute(_PAGES).all() == pages
            assert connection.execute(_VERSIONS).all() == versions
            assert {table: _schema(connection, table) for table in legacy} == legacy

        command.upgrade(config, _REVISION)
        with engine.connect() as connection:
            assert connection.execute(_PAGES).all() == pages
            assert connection.execute(_VERSIONS).all() == versions
