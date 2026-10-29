"""Persist skill/artifact creation ownership independently of availability."""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = "0265_catalog_owner_scope"
down_revision = "0263_agent_retrieval_mode"
branch_labels = None
depends_on = None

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
    connection = op.get_bind()
    for table, resource_type in _TABLES:
        # The old save path recorded this exact marker on parent and leaf
        # availability bindings. Conflicting or incomplete receipts cannot be
        # silently reclassified as tenant-wide definitions.
        malformed = connection.execute(
            sa.text(f"""
                SELECT b.resource_id
                FROM scoped_resource_bindings b
                JOIN {table} c ON c.id::text = b.resource_id
                WHERE b.resource_type = :resource_type
                  AND b.binding_document @> '{{"scoped_creation": true}}'::jsonb
                GROUP BY b.resource_id
                HAVING count(DISTINCT jsonb_build_object(
                    'provider', b.provider,
                    'scope_type', b.binding_document->>'scoped_creation_scope_type',
                    'scope_id', b.binding_document->>'scoped_creation_scope_id'
                )) <> 1 OR bool_or(
                    jsonb_typeof(b.binding_document->'scoped_creation_scope_type') IS DISTINCT FROM 'string'
                    OR jsonb_typeof(b.binding_document->'scoped_creation_scope_id') IS DISTINCT FROM 'string'
                    OR btrim(b.provider) = '' OR b.provider <> btrim(b.provider)
                    OR btrim(b.binding_document->>'scoped_creation_scope_type') = ''
                    OR btrim(b.binding_document->>'scoped_creation_scope_id') = ''
                    OR b.binding_document->>'scoped_creation_scope_type'
                       <> btrim(b.binding_document->>'scoped_creation_scope_type')
                    OR b.binding_document->>'scoped_creation_scope_id'
                       <> btrim(b.binding_document->>'scoped_creation_scope_id')
                ) LIMIT 1
            """),
            {"resource_type": resource_type},
        ).first()
        if malformed is not None:
            raise RuntimeError(f"Cannot classify {table} creation ownership: conflicting or invalid scope receipts")

        op.add_column(table, sa.Column("owner_scope", postgresql.JSONB(), nullable=True))
        op.create_check_constraint(f"ck_{table}_owner_scope", table, _OWNER_CHECK)
        connection.execute(
            sa.text(f"""
                WITH owners AS (
                    SELECT b.resource_id, (jsonb_agg(DISTINCT jsonb_build_object(
                        'provider', b.provider,
                        'scope_type', b.binding_document->>'scoped_creation_scope_type',
                        'scope_id', b.binding_document->>'scoped_creation_scope_id'
                    ))->0) AS owner_scope
                    FROM scoped_resource_bindings b
                    WHERE b.resource_type = :resource_type
                      AND b.binding_document @> '{{"scoped_creation": true}}'::jsonb
                    GROUP BY b.resource_id
                )
                UPDATE {table} c SET owner_scope = owners.owner_scope
                FROM owners WHERE c.id::text = owners.resource_id
            """),
            {"resource_type": resource_type},
        )


def downgrade() -> None:
    connection = op.get_bind()
    for table, _kind in _TABLES:
        if connection.execute(sa.text(f"SELECT 1 FROM {table} WHERE owner_scope IS NOT NULL LIMIT 1")).first():
            raise RuntimeError("Cannot discard catalog creation ownership while scoped definitions exist")
    for table, _kind in reversed(_TABLES):
        op.drop_constraint(f"ck_{table}_owner_scope", table, type_="check")
        op.drop_column(table, "owner_scope")
