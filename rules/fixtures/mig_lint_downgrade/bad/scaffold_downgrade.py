# path: agentflow_core/migrations/versions/0901_widget_flags.py
from alembic import op

revision = "0901_widget_flags"
down_revision = "0900_previous"


def upgrade() -> None:
    op.drop_column("widgets", "legacy_flag")


def downgrade() -> None:
    raise NotImplementedError("Write the inverse")  # expect: MIG-3/downgrade
