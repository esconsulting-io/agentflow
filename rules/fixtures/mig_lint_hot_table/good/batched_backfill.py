# path: agentflow_core/migrations/versions/0900_part_status.py
from alembic import op

revision = "0900_part_status"
down_revision = "0899_previous"


def upgrade() -> None:
    op.add_column("conversation_parts", "status")
    op.execute("UPDATE widgets SET status = 'done'")


def downgrade() -> None:
    op.drop_column("conversation_parts", "status")
