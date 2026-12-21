# path: agentflow_core/migrations/versions/0900_widget_index.py
from alembic import op

revision = "0900_widget_index"
down_revision = "0899_previous"


def upgrade() -> None:
    op.create_index("ix_conversations_flag", "conversations", ["flag"])  # expect: MIG-4/online-index
    op.execute("CREATE INDEX ix_conv_raw ON conversations (id)")  # expect: MIG-4/online-index


def downgrade() -> None:
    op.drop_index("ix_conversations_flag")
    op.drop_index("ix_conv_raw")
