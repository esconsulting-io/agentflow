# path: agentflow_core/migrations/versions/0900_widget_index.py
from alembic import op
import sqlalchemy as sa

from migrations import online_index_v1

revision = "0900_widget_index"
down_revision = "0899_previous"


def upgrade() -> None:
    op.create_table("widgets", sa.Column("id", sa.Integer, primary_key=True))
    op.create_index("ix_widgets_id", "widgets", ["id"])
    op.execute("CREATE INDEX ix_widgets_raw ON widgets (id)")
    op.create_index("ix_conv_flag", "conversations", ["flag"], postgresql_concurrently=True)
    online_index_v1.create_index_concurrently(
        "ix_conversations_flag", "CREATE INDEX CONCURRENTLY ix_conversations_flag ON conversations (id)"
    )


def downgrade() -> None:
    online_index_v1.drop_index_concurrently("ix_conversations_flag")
    op.drop_table("widgets")
