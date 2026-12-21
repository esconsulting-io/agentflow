# path: agentflow_core/migrations/versions/0900_widget_flags.py
from alembic import op

revision = "0900_widget_flags"
down_revision = "0899_previous"


def upgrade() -> None:
    op.drop_column("widgets", "legacy_flag")


def downgrade() -> None:  # expect: MIG-3/downgrade
    pass
