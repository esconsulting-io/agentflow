# path: agentflow_core/migrations/versions/0900_widget_flags.py
from alembic import op

from migrations.irreversible import IrreversibleMigration

revision = "0900_widget_flags"
down_revision = "0899_previous"


def upgrade() -> None:
    op.drop_column("widgets", "legacy_flag")


def downgrade() -> None:
    raise IrreversibleMigration("the dropped flag's values are gone")
