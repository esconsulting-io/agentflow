# path: agentflow_core/migrations/versions/0900_part_status.py
from alembic import op

revision = "0900_part_status"
down_revision = "0899_previous"


def upgrade() -> None:
    op.execute("UPDATE conversation_parts SET status = 'done'")  # expect: MIG-5/hot-table
    op.execute("DELETE FROM kb_chunks WHERE embedding IS NULL")  # expect: MIG-5/hot-table


def downgrade() -> None:
    op.execute("SELECT 1")
