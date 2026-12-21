"""Forgotten memories are deleted rows: drop ``memories.deleted_at``.

Forgetting a memory (``forget_memory``, ``DELETE /memories/{id}``, a batch delete, a core duplicate collapse) deletes
the row with its content and embedding. Rows that carry ``deleted_at`` were forgotten when forgetting only marked
them and every query excluded them; the upgrade deletes them, then drops the column. The scope index that was partial
on ``deleted_at IS NULL`` is rebuilt over every row.

The delete is irreversible; the downgrade restores the column and the partial index, not the deleted rows.

``backward_compatible = False``: the previous release reads and writes ``deleted_at``.

Revision ID: 0359_memories_hard_delete
Revises: 0358_guardrail_catalog_columns
Create Date: 2026-11-21
"""

from alembic import op
import sqlalchemy as sa

revision = "0359_memories_hard_delete"
down_revision = "0358_guardrail_catalog_columns"
branch_labels = None
depends_on = None
backward_compatible = False

_INDEX_NAME = "idx_memories_owner_partition_kind"


def upgrade() -> None:
    op.execute(sa.text(f"DROP INDEX IF EXISTS {_INDEX_NAME}"))
    op.execute(sa.text("DELETE FROM memories WHERE deleted_at IS NOT NULL"))
    op.drop_column("memories", "deleted_at")
    op.execute(sa.text(f"CREATE INDEX {_INDEX_NAME} ON memories (owner_user_id, scope_partition_key, kind)"))


def downgrade() -> None:
    op.execute(sa.text(f"DROP INDEX IF EXISTS {_INDEX_NAME}"))
    op.add_column("memories", sa.Column("deleted_at", sa.DateTime(), nullable=True))
    op.execute(
        sa.text(
            f"CREATE INDEX {_INDEX_NAME} ON memories (owner_user_id, scope_partition_key, kind) "
            "WHERE deleted_at IS NULL"
        )
    )
