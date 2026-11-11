"""Allow inactive skills and artifact types to release their names.

Revision ID: 0277_reuse_inactive_catalog_names
Revises: 0276_drop_delisted_openrouter_nemotron
Create Date: 2026-09-28
"""

from alembic import op
import sqlalchemy as sa

revision = "0277_reuse_inactive_catalog_names"
down_revision = "0276_drop_delisted_openrouter_nemotron"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    # Keep the existing all-row constraints in place while building the
    # replacement indexes, so concurrent writes cannot create duplicate active
    # names during the transition.
    with op.get_context().autocommit_block():
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_skills_active_name")
        op.execute("CREATE UNIQUE INDEX CONCURRENTLY idx_skills_active_name ON skills (name) WHERE is_active = true")
        op.execute("DROP INDEX CONCURRENTLY IF EXISTS idx_artifacts_active_name")
        op.execute(
            "CREATE UNIQUE INDEX CONCURRENTLY idx_artifacts_active_name ON artifacts (name) WHERE is_active = true"
        )

    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("ALTER TABLE skills DROP CONSTRAINT skills_name_key")
    op.execute("ALTER TABLE artifacts DROP CONSTRAINT artifact_types_name_key")


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.execute("SET LOCAL statement_timeout = '30s'")
    op.execute("LOCK TABLE artifacts, skills IN ACCESS EXCLUSIVE MODE")

    duplicates = {}
    for table_name in ("artifacts", "skills"):
        names = (
            op.get_bind()
            .execute(sa.text(f"SELECT name FROM {table_name} GROUP BY name HAVING count(*) > 1 ORDER BY name LIMIT 5"))
            .scalars()
            .all()
        )
        if names:
            duplicates[table_name] = ", ".join(repr(name) for name in names)
    if duplicates:
        details = "; ".join(f"{table}: {names}" for table, names in duplicates.items())
        raise RuntimeError(
            "Cannot restore all-row catalog name uniqueness while duplicate rows exist; "
            f"resolve these names first: {details}"
        )

    op.execute("ALTER TABLE skills ADD CONSTRAINT skills_name_key UNIQUE (name)")
    op.execute("ALTER TABLE artifacts ADD CONSTRAINT artifact_types_name_key UNIQUE (name)")
    op.drop_index("idx_skills_active_name", table_name="skills")
    op.drop_index("idx_artifacts_active_name", table_name="artifacts")
