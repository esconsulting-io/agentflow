"""Preserve execution_metrics audit rows when a conversation is deleted.

``execution_metrics`` holds token-spend / cost-attribution audit data. Its
``conversation_id`` FK was ``ondelete=CASCADE`` with ``NOT NULL``, so deleting a
conversation wiped its cost rows — violating the audit-survival invariant that
keeps cost / metric / outbox data alive across superseded turns.

This makes ``conversation_id`` nullable and repoints the FK to
``ondelete=SET NULL`` so a conversation delete nulls the link and the cost rows
survive. The legacy ``execution_metrics`` branch of the usage rollup already
left-joins conversations, so orphaned rows still contribute to spend totals.

Revision ID: 0101_execution_metrics_survive_conversation_delete
Revises: 0100_tenant_integrations
Create Date: 2026-06-15
"""

from __future__ import annotations

from alembic import op
import sqlalchemy as sa

revision = "0101_execution_metrics_survive_conversation_delete"
down_revision = "0100_tenant_integrations"
branch_labels = None
depends_on = None
backward_compatible = False


_FK_LOOKUP = sa.text(
    """
    SELECT con.conname
    FROM pg_constraint con
    JOIN pg_class rel ON rel.oid = con.conrelid
    JOIN pg_attribute att
        ON att.attrelid = con.conrelid
       AND att.attnum = ANY (con.conkey)
    WHERE con.contype = 'f'
      AND rel.relname = 'execution_metrics'
      AND att.attname = 'conversation_id'
    """
)


def _conversation_fk_name(bind: sa.engine.Connection) -> str:
    name = bind.execute(_FK_LOOKUP).scalar()
    if name is None:
        raise RuntimeError("execution_metrics.conversation_id foreign key not found")
    return name


def upgrade() -> None:
    bind = op.get_bind()
    op.drop_constraint(_conversation_fk_name(bind), "execution_metrics", type_="foreignkey")
    op.alter_column("execution_metrics", "conversation_id", existing_type=sa.String(255), nullable=True)
    op.create_foreign_key(
        "execution_metrics_conversation_id_fkey",
        "execution_metrics",
        "conversations",
        ["conversation_id"],
        ["id"],
        ondelete="SET NULL",
    )


def downgrade() -> None:
    bind = op.get_bind()
    # Orphaned rows are the cost / token-spend audit data this migration
    # preserves. Restoring NOT NULL cannot keep them, so refuse rather than
    # silently destroy: the operator must re-attach or purge them first.
    orphaned = bind.execute(
        sa.text("SELECT count(*) FROM execution_metrics WHERE conversation_id IS NULL")
    ).scalar_one()
    if orphaned:
        raise RuntimeError(
            f"Cannot downgrade: {orphaned} execution_metrics rows have a null conversation_id "
            "(audit rows whose conversation was deleted). Re-attach or delete them before reverting."
        )
    op.drop_constraint(_conversation_fk_name(bind), "execution_metrics", type_="foreignkey")
    op.alter_column("execution_metrics", "conversation_id", existing_type=sa.String(255), nullable=False)
    op.create_foreign_key(
        "execution_metrics_conversation_id_fkey",
        "execution_metrics",
        "conversations",
        ["conversation_id"],
        ["id"],
        ondelete="CASCADE",
    )
