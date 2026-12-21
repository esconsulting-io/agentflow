# path: agentflow_core/migrations/versions/0900_widget_flags.py
from alembic import op

revision = "0900_widget_flags"
down_revision = "0899_previous"


def upgrade() -> None:
    op.add_column("widgets", "flag")


def downgrade() -> None:
    op.drop_column("widgets", "flag")
