# path: agentflow_core/migrations/versions/0900_widget_flags.py
from alembic import op

from migrations import online_index_v1
from migrations.irreversible import IrreversibleMigration

revision = "0900_widget_flags"
down_revision = "0899_previous"


def upgrade() -> None:
    online_index_v1.create_index_concurrently("ix_w", "CREATE INDEX CONCURRENTLY ix_w ON widgets (id)")
    op.add_column("widgets", "flag")


def downgrade() -> None:
    raise IrreversibleMigration("keeps the flag")
