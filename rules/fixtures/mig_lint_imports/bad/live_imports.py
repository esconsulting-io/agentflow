# path: agentflow_core/migrations/versions/0900_widget_flags.py
from alembic import op

from agentflow_core.database import models  # expect: MIG-5/imports

revision = "0900_widget_flags"
down_revision = "0899_previous"


def upgrade() -> None:
    from agentflow_core.config import settings  # expect: MIG-5/imports

    op.add_column(models.Widget.__tablename__, settings.FLAG)


def downgrade() -> None:
    op.drop_column("widgets", "flag")
