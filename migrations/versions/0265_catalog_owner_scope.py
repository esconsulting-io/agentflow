"""Expand ownership columns only; explicit activation owns receipt classification."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0265_catalog_owner_scope"
down_revision = "0263_agent_retrieval_mode"
branch_labels = None
depends_on = None
backward_compatible = False

_TABLES = (("skills", "skill"), ("artifacts", "artifact_type"))
_OWNER_CHECK = """
    owner_scope IS NULL OR (
        jsonb_typeof(owner_scope) = 'object'
        AND owner_scope ?& ARRAY['provider', 'scope_type', 'scope_id']
        AND owner_scope - 'provider' - 'scope_type' - 'scope_id' = '{}'::jsonb
        AND jsonb_typeof(owner_scope->'provider') = 'string'
        AND jsonb_typeof(owner_scope->'scope_type') = 'string'
        AND jsonb_typeof(owner_scope->'scope_id') = 'string'
        AND length(btrim(owner_scope->>'provider')) > 0
        AND length(btrim(owner_scope->>'scope_type')) > 0
        AND length(btrim(owner_scope->>'scope_id')) > 0
        AND owner_scope->>'provider' = btrim(owner_scope->>'provider')
        AND owner_scope->>'scope_type' = btrim(owner_scope->>'scope_type')
        AND owner_scope->>'scope_id' = btrim(owner_scope->>'scope_id')
    )
"""


def upgrade() -> None:
    for table, _resource_type in _TABLES:
        op.add_column(table, sa.Column("owner_scope", postgresql.JSONB(), nullable=True))
        op.create_check_constraint(f"ck_{table}_owner_scope", table, _OWNER_CHECK)


def downgrade() -> None:
    connection = op.get_bind()
    for table, _kind in _TABLES:
        if connection.execute(
            sa.text(f"""
            SELECT 1 FROM {table} c
            WHERE c.owner_scope IS NOT NULL OR EXISTS (
                SELECT 1 FROM scoped_resource_bindings b
                WHERE b.resource_type=:kind AND b.resource_id=c.id::text
                  AND b.binding_document @> '{{"scoped_creation": true}}'::jsonb
            ) LIMIT 1
        """),
            {"kind": _kind},
        ).first():
            raise RuntimeError("Cannot discard catalog creation ownership while scoped definitions or receipts exist")
    for table, _kind in reversed(_TABLES):
        op.drop_constraint(f"ck_{table}_owner_scope", table, type_="check")
        op.drop_column(table, "owner_scope")
