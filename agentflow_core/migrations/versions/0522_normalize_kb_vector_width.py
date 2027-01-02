"""Align historical narrow knowledge-base vector storage with Core's fixed 1536-wide vectors.

Historical installations may store native 1024-wide vectors. Core pads those
vectors with zeros when writing. Preserve existing coordinates and pad only
narrow columns, without changing the model or source metadata.
"""

from alembic import op
import sqlalchemy as sa

from agentflow_core.migrations.irreversible import IrreversibleMigration

revision = "0522_normalize_kb_vector_width"
down_revision = "0521_execute_code"
branch_labels = None
depends_on = None
backward_compatible = False
incompatible_reason = (
    "Existing writers target the same columns with 1536 coordinates, which narrow columns reject. "
    "An expand/contract rollout would require dual writes. Stop writers for the table rewrite and index rebuild. "
    "Approved by Alec Juknievich."
)

_VECTOR_FIELDS = ("embedding", "title_embedding", "description_embedding", "context_embedding")


def upgrade() -> None:
    connection = op.get_bind()
    if connection.scalar(
        sa.text(
            "SELECT EXISTS (SELECT FROM pg_attribute WHERE "
            "attrelid = 'public.kb_documents'::regclass AND attname = 'embedding_dim' AND NOT attisdropped)"
        )
    ):
        raise RuntimeError("Vector width migration requires Core's fixed-schema migration 0365")
    types = dict(
        connection.execute(
            sa.text("""
        SELECT a.attname, format_type(a.atttypid, a.atttypmod)
        FROM pg_attribute a JOIN pg_type t ON t.oid = a.atttypid
        WHERE a.attrelid = 'public.kb_documents'::regclass
          AND a.attnum > 0 AND NOT a.attisdropped AND t.typname = 'vector'
    """)
        ).all()
    )
    for field in _VECTOR_FIELDS:
        if types.get(field) not in {"vector(1024)", "vector(1536)"}:
            raise RuntimeError(f"Unexpected knowledge-base vector type for {field}: {types.get(field)}")
    if all(types[field] == "vector(1536)" for field in _VECTOR_FIELDS):
        return
    connection.execute(sa.text("LOCK TABLE public.kb_documents IN ACCESS EXCLUSIVE MODE"))
    for field in _VECTOR_FIELDS:
        if types[field] == "vector(1024)":
            quoted = connection.dialect.identifier_preparer.quote_identifier(field)
            # PostgreSQL rebuilds indexes dependent on the altered column.
            connection.execute(
                sa.text(f"""
                ALTER TABLE public.kb_documents ALTER COLUMN {quoted} TYPE vector(1536)
                USING CASE WHEN {quoted} IS NULL THEN NULL ELSE
                    ({quoted}::real[] || array_fill(0::real, ARRAY[512]))::vector(1536)
                END
            """)
            )


def downgrade() -> None:
    raise IrreversibleMigration("Vector-width rollback requires reviewed snapshots and a drained runtime")
