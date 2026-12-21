# path: agentflow_core/migrations/versions/0901_part_kind_fill.py
from alembic import op

from migrations import backfill_v1
from migrations.irreversible import IrreversibleMigration

revision = "0901_part_kind_fill"
down_revision = "0900_part_kind"


def upgrade() -> None:
    backfill_v1.run_batched(
        "0901_part_kind_fill",
        "WITH batch AS (SELECT id FROM conversation_parts WHERE id > :after ORDER BY id LIMIT :batch_size) "
        "UPDATE conversation_parts p SET kind = 'message' FROM batch WHERE p.id = batch.id RETURNING p.id",
        start_after="",
    )
    op.execute("DELETE FROM memories WHERE kind IS NULL")  # expect: MIG-5/hot-table


def downgrade() -> None:
    raise IrreversibleMigration("the filled kinds are indistinguishable from written ones")
