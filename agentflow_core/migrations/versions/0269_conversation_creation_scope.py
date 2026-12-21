"""Record verified creation scope without attributing historical conversations.

Revision ID: 0269_conversation_creation_scope
Revises: 0268_conversation_cursor_indexes
"""

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects.postgresql import JSONB

revision = "0269_conversation_creation_scope"
down_revision = "0268_conversation_cursor_indexes"
branch_labels = None
depends_on = None
backward_compatible = False


def upgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.add_column("conversations", sa.Column("creation_scope", JSONB(none_as_null=True), nullable=True))


def downgrade() -> None:
    op.execute("SET LOCAL lock_timeout = '5s'")
    op.drop_column("conversations", "creation_scope")
