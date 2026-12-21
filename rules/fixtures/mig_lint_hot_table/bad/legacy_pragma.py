# path: agentflow_core/migrations/versions/0900_part_status.py
from alembic import op

revision = "0900_part_status"
down_revision = "0899_previous"


def upgrade() -> None:
    # An uncased waiver (the old pragma names no case) is debt on a blocking rule.
    op.execute("UPDATE kb_chunks SET x = 1")  # migration-lint: allow MIG-5/hot-table table is empty  # expect: MIG-5/hot-table


def downgrade() -> None:
    op.execute("SELECT 1")
